"""The controller's Lean check: sandbox boundaries, output limits and honest failure receipts.

Lean, bubblewrap and prlimit are scripted here; real toolchains are exercised in local audits.
"""

import json
import re
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from matharcs.config import LeanConfig
from matharcs.formalize import lean
from matharcs.formalize.lean import (
    _output_budget_error,
    _run,
    check_submission,
    passed,
    preflight,
    source_scan,
    strip_comments,
    submission_hash,
)
from matharcs.models import FormalFile, FormalizationInput, FormalSubmission, digest

RUN_ID = "run-000000000000"
SOURCE = "theorem target : True := True.intro\n"


def submission(files=None, declarations=("target",), module_root=""):
    files = files or {"Example.lean": SOURCE}
    return FormalSubmission(
        statement="theorem target : True",
        files=[FormalFile(path=path, size=len(text.encode()), sha256=digest(text), content=text)
               for path, text in files.items()],
        module_root=module_root, declarations=list(declarations),
    )


def check(store, value=None, settings=None, **options):
    return check_submission(store, RUN_ID, settings or LeanConfig(), value or submission(), **options)


def mounted(command, target):
    """The host directory a sandbox command mounts at ``target``, and whether it is writable."""
    for index in range(2, len(command)):
        if command[index] == target and command[index - 2] in {"--bind", "--ro-bind"}:
            return Path(command[index - 1]), command[index - 2] == "--bind"
    raise AssertionError(f"{target} is not mounted in the sandbox")


class Sandbox:
    """Stands in for the sandboxed Lean processes and records every step the controller starts.

    By default each compilation writes its object, each replay succeeds and the inspector
    reports every requested declaration with ``axioms``. ``step`` may answer a step itself.
    """

    def __init__(self, monkeypatch, *, axioms=(), step=None):
        self.steps, self.axioms, self.step = [], list(axioms), step
        monkeypatch.setattr(lean, "_run", self.run)

    @property
    def labels(self):
        return [step.label for step in self.steps]

    def run(self, command, directory, label, deadline, interrupted):
        step = SimpleNamespace(command=command, directory=directory, label=label,
                               deadline=deadline, interrupted=interrupted)
        self.steps.append(step)
        answer = self.step(step) if self.step else None
        if answer is not None:
            return answer
        text = ""
        if label.startswith("compile"):
            (mounted(command, "/out")[0] / command[-1]).with_suffix(".olean").write_bytes(b"object")
        elif label == "inspect":
            names = command[len(command) - command[::-1].index("--"):]
            text = json.dumps([{"name": name, "module": "Example", "type": "True",
                                "axioms": self.axioms} for name in names])
        return {"status": "OK", "returncode": 0, "output": text}


@pytest.fixture
def no_execution(monkeypatch):
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: pytest.fail("Must not execute"))
    monkeypatch.setattr(lean, "_run", lambda *a, **k: pytest.fail("Must not start a sandbox"))


@pytest.fixture
def scripted_tools(tmp_path, monkeypatch):
    toolchain = tmp_path / "trusted"
    (toolchain / "bin").mkdir(parents=True)
    (toolchain / "bin/leanchecker").touch()
    monkeypatch.setattr(lean.shutil, "which", lambda name: str(toolchain / "bin" / name))
    monkeypatch.setattr(subprocess, "run", lambda command, **kwargs: SimpleNamespace(
        stdout=str(toolchain) if command[-1] == "--print-prefix" else "Lean scripted fixture",
    ))
    return toolchain


# Requests are validated before any tool is looked up or started.

def test_missing_sandbox_never_falls_back_to_direct_execution(store, monkeypatch, no_execution):
    monkeypatch.setattr(lean.shutil, "which", lambda name: None)
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: pytest.fail("Must not execute"))
    result = check(store)
    assert result["status"] == "UNAVAILABLE"
    assert "no unsandboxed fallback" in result["reason"]
    assert not passed(result)


@pytest.mark.parametrize("missing", ["lean", "bwrap", "prlimit"])
def test_one_missing_tool_is_enough_to_refuse(store, monkeypatch, no_execution, missing):
    monkeypatch.setattr(lean.shutil, "which", lambda name: None if name == missing else f"/usr/bin/{name}")
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: pytest.fail("Must not execute"))
    result = check(store)
    assert result["status"] == "UNAVAILABLE"
    assert "no unsandboxed fallback" in result["reason"]
    assert "artifact" not in result and not store.run_dir(RUN_ID).exists()


@pytest.mark.parametrize("path", [
    "../secret.lean", "/outside/Secret.lean", "sub/../Secret.lean", "./Example.lean", "Example.txt",
    "Example", "two words.lean", "a-b.lean", ".hidden.lean", "Example.lean/", "Ex;touch marker.lean",
])
def test_request_cannot_name_paths_outside_plain_lean_modules(store, scripted_tools, no_execution, path):
    result = check(store, submission({path: SOURCE}))
    assert result["status"] == "UNAVAILABLE"
    assert "plain module names" in result["reason"]


@pytest.mark.parametrize("declaration", [
    "target; touch marker", "target --run", "$(touch marker)", "two words", "", "-o", "Main..target",
    "Main.target\n",
])
def test_request_cannot_inject_commands_through_declaration_names(
    store, scripted_tools, no_execution, declaration,
):
    result = check(store, submission(declarations=[declaration]))
    assert result["status"] == "UNAVAILABLE"
    assert "plain identifiers" in result["reason"]


@pytest.mark.parametrize("files,declarations", [
    (["formal/Example.lean", "formal/Example.lean"], ["target"]),
    (["formal/Example.lean"], ["target", "target"]),
])
def test_a_formalization_lists_each_file_and_declaration_once(files, declarations):
    with pytest.raises(ValueError, match="once"):
        FormalizationInput(statement="theorem target : True", files=files, declarations=declarations)


def test_a_submission_without_sources_is_not_a_formal_success():
    with pytest.raises(ValueError):
        FormalSubmission(statement="theorem target : True", files=[], declarations=["target"])
    assert not passed(None) and not passed({})


@pytest.mark.parametrize("root,reason", [
    ("../proof", "Module root must be a plain directory path"),
    ("proof/..", "Module root must be a plain directory path"),
    ("proof//src", "Module root must be a plain directory path"),
    ("proof\\src", "Module root must be a plain directory path"),
    (".", "Module root must be a plain directory path"),
    ("proof/./src", "Module root must be a plain directory path"),
    ("my-proof", "Module root must be a plain directory path"),
    # Surrounding slashes are dropped, so this is the workspace-relative root "proof".
    ("/proof", "inside the selected module root"),
])
def test_module_root_cannot_escape_or_change_path_interpretation(
    store, scripted_tools, no_execution, root, reason,
):
    result = check(store, submission(module_root=root))
    assert result["status"] == "UNAVAILABLE"
    assert reason in result["reason"]


def test_absolute_looking_module_root_is_read_inside_the_frozen_sources_only(
    store, scripted_tools, monkeypatch,
):
    def step(step):
        inputs, writable = mounted(step.command, "/src")
        assert not writable
        assert sorted(path.name for path in inputs.iterdir()) == ["Example.lean", "MathARCSInspector.lean"]
        assert not any(value in {"/proof", "/proof/"} for value in step.command)

    sandbox = Sandbox(monkeypatch, step=step)
    result = check(store, submission({"proof/Example.lean": SOURCE}, module_root="/proof/"))
    assert result["status"] == "KERNEL_REPLAYED"
    assert [source["module"] for source in result["sources"]] == ["Example"]
    assert sandbox.labels == ["compile-0", "replay-0", "inspect"]


@pytest.mark.parametrize("path", ["Example.lean", "proofs/Example.lean", "other/proof/Example.lean"])
def test_module_root_requires_every_requested_file_inside_it(store, scripted_tools, no_execution, path):
    result = check(store, submission({path: SOURCE}, module_root="proof"))
    assert result["status"] == "UNAVAILABLE"
    assert "inside the selected module root" in result["reason"]


@pytest.mark.parametrize("module", [
    "Init", "Lean", "Std", "Mathlib", "Mathlib/Injected", "MathARCSInspector", "Aesop", "Batteries",
    "Lean/Elab/Injected",
])
def test_module_root_cannot_hide_trusted_module_shadowing(store, scripted_tools, no_execution, module):
    result = check(store, submission({f"proof/{module}.lean": SOURCE}, module_root="proof"))
    assert result["status"] == "UNAVAILABLE"
    assert "shadow a trusted library or the inspector" in result["reason"]
    # The same module name is refused when no module root is selected.
    assert check(store, submission({f"{module}.lean": SOURCE}))["status"] == "UNAVAILABLE"


def test_receipt_carries_the_source_scan_whether_or_not_a_check_can_run(store, scripted_tools, monkeypatch):
    value = submission({"Example.lean": "theorem target : True := by\n  sorry\n"})
    found = [{"path": "Example.lean", "token": "sorry", "line": 2}]
    Sandbox(monkeypatch, axioms=["sorryAx"])
    checked = check(store, value)
    assert checked["status"] == "REJECTED" and checked["source_scan"]["placeholders"] == found
    monkeypatch.setattr(lean.shutil, "which", lambda name: None)
    unchecked = check(store, value)
    # A textual hint is never a verdict: without a kernel check the receipt stays UNAVAILABLE.
    assert unchecked["status"] == "UNAVAILABLE" and unchecked["source_scan"]["placeholders"] == found
    assert unchecked["submission_sha256"] == checked["submission_sha256"] == submission_hash(value)


# The toolchain itself is trusted, but it must be resolvable and complete.

def test_toolchain_without_leanchecker_cannot_replay(store, scripted_tools, no_execution):
    (scripted_tools / "bin/leanchecker").unlink()
    result = check(store)
    assert result["status"] == "UNAVAILABLE"
    assert "leanchecker" in result["reason"]


@pytest.mark.parametrize("error", [
    OSError("PRIVATE_HOST_PATH_SENTINEL"),
    subprocess.TimeoutExpired(["lean"], 5),
    subprocess.CalledProcessError(1, ["lean"], stderr="PRIVATE_HOST_PATH_SENTINEL"),
])
def test_unresolvable_toolchain_is_unavailable_without_host_details(
    store, scripted_tools, no_execution, monkeypatch, error,
):
    def fail(*args, **kwargs):
        raise error

    monkeypatch.setattr(subprocess, "run", fail)
    result = check(store)
    assert result["status"] == "UNAVAILABLE"
    assert "Cannot resolve the configured Lean toolchain" in result["reason"]
    assert "SENTINEL" not in json.dumps(result)


@pytest.mark.parametrize("kind,reason", [
    ("missing", "Cannot resolve the configured Lean toolchain or prebuilt libraries"),
    ("file", "Configured prebuilt Lean libraries must be directories"),
])
def test_prebuilt_libraries_must_be_existing_directories(store, scripted_tools, no_execution, kind, reason):
    if kind == "file":
        (store.root / "library").write_text("not a directory")
    result = check(store, settings=LeanConfig(library_paths=["library"]))
    assert result["status"] == "UNAVAILABLE"
    assert result["reason"] == reason


# Scripted compilation, replay and inspection.

def test_explicit_module_root_preserves_bytes_and_module_dependencies(store, scripted_tools, monkeypatch):
    contents = {
        "Lib/Lemmas.lean": "namespace Lemmas\ntheorem helper : ∀ n : Nat, n = n := fun _ => rfl\nend Lemmas\n",
        "Main.lean": "import Lib.Lemmas\nnamespace Main\ntheorem target : True := True.intro\nend Main\n",
    }
    value = submission({"proof/" + path: text for path, text in contents.items()},
                       declarations=["Main.target"], module_root="proof")

    def step(step):
        command = step.command
        assert "--unshare-all" in command
        inputs, writable = mounted(command, "/src")
        assert not writable and not (inputs / "proof").exists()
        for path, text in contents.items():
            assert (inputs / path).read_bytes() == text.encode()
        if step.label.startswith("compile"):
            assert command[-1] in contents
        elif step.label == "inspect":
            assert "Lib.Lemmas" in command and "Main" in command
            return {"status": "OK", "returncode": 0, "output": json.dumps(
                [{"name": "Main.target", "module": "Main", "type": "True", "axioms": []}])}
        else:
            assert command[-1] in {"Lib.Lemmas", "Main"}

    sandbox = Sandbox(monkeypatch, step=step)
    result = check(store, value)
    assert result["status"] == "KERNEL_REPLAYED"
    assert sandbox.labels == ["compile-0", "compile-1", "replay-0", "replay-1", "inspect"]
    assert result["request"]["module_root"] == "proof"
    assert result["request"]["declarations"] == ["Main.target"]
    assert [source["module"] for source in result["sources"]] == ["Lib.Lemmas", "Main"]
    assert [source["path"] for source in result["sources"]] == [item.path for item in value.files]
    assert [source["sha256"] for source in result["sources"]] == [digest(text) for text in contents.values()]


@pytest.mark.parametrize("axioms,expected", [
    ([], "KERNEL_REPLAYED"), (["propext", "Classical.choice", "Quot.sound"], "KERNEL_REPLAYED"),
    (["sorryAx"], "REJECTED"), (["fake"], "REJECTED"), (["Lean.ofReduceBool"], "REJECTED"),
    (["propext", "sorryAx"], "REJECTED"),
])
def test_receipt_uses_frozen_objects_and_inspector_output(store, scripted_tools, monkeypatch, axioms, expected):
    def step(step):
        command, label = step.command, step.label
        assert "--unshare-all" in command and "--clearenv" in command
        assert "--as=8589934592" in command
        assert "--setenv" in command and "LEAN_STACK_SIZE_KB" in command
        assert all("lake" not in value for value in command)
        if label.startswith("compile"):
            output, writable = mounted(command, "/out")
            assert writable
            (output / "Example.olean").write_bytes(b"scripted object fixture")
            text = "fake stdout: success, no axioms"  # Must never be parsed as inspection evidence.
        elif label == "inspect":
            assert "--bind" not in command  # Compilation outputs are frozen before inspection.
            text = json.dumps([{"name": "target", "module": "Example", "type": "True", "axioms": axioms}])
        else:
            assert "--bind" not in command
            text = "scripted replay"
        (step.directory / f"{label}.log").write_text(text)
        return {"status": "OK", "returncode": 0, "output": text, "log": f"{label}.log"}

    sandbox = Sandbox(monkeypatch, step=step)
    value = submission()
    result = check(store, value, LeanConfig(address_space_mb=8192), problem_sha256=digest("P"))
    assert result["status"] == expected
    assert passed(result) is (expected == "KERNEL_REPLAYED")
    assert len(sandbox.steps) == 3
    assert result["statement_alignment"] == "NOT_CERTIFIED"
    assert result["problem_sha256"] == digest("P")
    assert result["submission_sha256"] == submission_hash(value) and "candidate_sha256" not in result
    assert result["sources"][0]["sha256"] == value.files[0].sha256
    assert result["objects"][0]["sha256"] == digest("scripted object fixture")
    assert result["declarations"][0]["axioms"] == axioms
    assert result["source_scan"] == {"placeholders": [], "truncated": False}
    assert result["lean_version"] == "Lean scripted fixture"
    # The receipt and the step logs are kept together under the run's formal checks.
    assert re.fullmatch(r"formal/checks/[a-f0-9]{64}/receipt\.json", result["artifact"])
    saved = store.root / "runs" / RUN_ID / result["artifact"]
    assert json.loads(saved.read_text()) == result
    assert {step.directory for step in sandbox.steps} == {saved.parent}
    assert sorted(path.name for path in saved.parent.iterdir()) == [
        "compile-0.log", "inspect.log", "receipt.json", "replay-0.log",
    ]


def test_sandbox_has_no_network_or_host_environment_and_binds_sources_read_only(
    store, scripted_tools, monkeypatch,
):
    (store.root / "library").mkdir()
    sandbox = Sandbox(monkeypatch)
    settings = LeanConfig(library_paths=["library"], memory_mb=2048, max_object_mb=8)
    assert check(store, settings=settings)["status"] == "KERNEL_REPLAYED"
    for step in sandbox.steps:
        command = step.command
        separator = command.index("--")
        assert command[0] == str(scripted_tools / "bin/prlimit")
        assert f"--fsize={8 * 1024 * 1024}" in command[:separator] and "--nofile=256" in command[:separator]
        assert command[separator + 1] == str(scripted_tools / "bin/bwrap")
        for flag in ("--unshare-all", "--die-with-parent", "--new-session", "--clearenv"):
            assert flag in command
        assert "--share-net" not in command and "--dev-bind" not in command
        # Only these variables exist inside the sandbox; nothing is inherited from the host.
        names = [command[index + 1] for index, value in enumerate(command) if value == "--setenv"]
        assert names == ["PATH", "LEAN_NUM_THREADS", "LEAN_STACK_SIZE_KB", "LEAN_PATH"]
        assert command[command.index("LEAN_PATH") + 1] == "/out:/lib0"
        assert command[command.index("LEAN_NUM_THREADS") + 1] == "1"
        assert mounted(command, "/lean") == (scripted_tools.resolve(), False)
        assert mounted(command, "/lib0") == ((store.root / "library").resolve(), False)
        assert mounted(command, "/src")[1] is False
        # Only compilation may write, and only to its own output directory.
        assert mounted(command, "/out")[1] is step.label.startswith("compile")
        assert [value for value in command if value == "--bind"] == (
            ["--bind"] if step.label.startswith("compile") else [])
        if step.label != "replay-0":
            assert command[command.index("-M") + 1] == "2048"
    # Replay and inspection read a fresh copy of the validated objects, not the compiler's directory.
    compiled, replayed, inspected = (mounted(step.command, "/out")[0] for step in sandbox.steps)
    assert replayed == inspected != compiled


def test_unexpected_compiler_outputs_cannot_shadow_inspector_imports(store, scripted_tools, monkeypatch):
    def step(step):
        output = mounted(step.command, "/out")[0]
        (output / "Example.olean").write_bytes(b"object")
        (output / "Lean.olean").write_bytes(b"injected library")
        return {"status": "OK", "returncode": 0, "output": ""}

    sandbox = Sandbox(monkeypatch, step=step)
    result = check(store)
    assert result["status"] == "ERROR"
    assert result["reason"] == "Formal check failed: Unexpected compiler output file: 'Lean.olean'"
    assert sandbox.labels == ["compile-0"]


def test_lean_module_ir_companions_are_bounded_recorded_and_excluded_from_replay(
    store, scripted_tools, monkeypatch,
):
    def step(step):
        if step.label.startswith("compile"):
            output = mounted(step.command, "/out")[0]
            for suffix in (".olean", ".olean.private", ".olean.server", ".ir", ".ir.sig"):
                (output / ("Example" + suffix)).write_bytes(suffix.encode())
            return {"status": "OK", "returncode": 0, "output": ""}
        assert "--bind" not in step.command
        frozen = mounted(step.command, "/out")[0]
        assert {p.name for p in frozen.iterdir()} == {
            "Example.olean", "Example.olean.private", "Example.olean.server",
        }

    sandbox = Sandbox(monkeypatch, step=step)
    result = check(store)
    assert result["status"] == "KERNEL_REPLAYED"
    assert sandbox.labels == ["compile-0", "replay-0", "inspect"]
    assert {item["path"] for item in result["compiler_auxiliary"]} == {"Example.ir", "Example.ir.sig"}
    assert all(item["disposition"] == "EXCLUDED_FROM_REPLAY" for item in result["compiler_auxiliary"])
    assert all(item["sha256"] == digest(item["path"].removeprefix("Example")) for item in result["compiler_auxiliary"])
    assert {item["path"] for item in result["objects"]} == {
        "Example.olean", "Example.olean.private", "Example.olean.server",
    }


@pytest.mark.parametrize("filename", ["Lean.ir", "Other.ir.sig", "Example.ilean", "Example.ir.extra"])
def test_ir_support_does_not_admit_other_modules_or_arbitrary_sidecars(
    store, scripted_tools, monkeypatch, filename,
):
    def step(step):
        output = mounted(step.command, "/out")[0]
        (output / "Example.olean").write_bytes(b"object")
        (output / filename).write_bytes(b"unexpected")
        return {"status": "OK", "returncode": 0, "output": ""}

    sandbox = Sandbox(monkeypatch, step=step)
    result = check(store)
    assert result["status"] == "ERROR"
    assert f"Unexpected compiler output file: {filename!r}" in result["reason"]
    assert sandbox.labels == ["compile-0"]


@pytest.mark.parametrize("kind", ["symlink", "hardlink", "size"])
def test_known_ir_companions_do_not_bypass_link_or_size_checks(store, scripted_tools, monkeypatch, kind):
    def step(step):
        output = mounted(step.command, "/out")[0]
        original = output / "Example.olean"
        original.write_bytes(b"object")
        target = output / "Example.ir"
        if kind == "symlink":
            target.symlink_to(original)
        elif kind == "hardlink":
            target.hardlink_to(original)
        else:
            with target.open("wb") as stream:
                stream.truncate(1_048_577)
        return {"status": "OK", "returncode": 0, "output": ""}

    sandbox = Sandbox(monkeypatch, step=step)
    result = check(store, settings=LeanConfig(max_object_mb=1))
    assert result["status"] == ("OUTPUT_LIMIT" if kind == "size" else "ERROR")
    assert sandbox.labels == ["compile-0"]
    assert "size limit" in result["reason"] if kind == "size" else "linked or special" in result["reason"]


def test_unexpected_host_exception_details_are_not_exposed(store, scripted_tools, monkeypatch):
    def host_error(*args, **kwargs):
        raise OSError("PRIVATE_HOST_PATH_OR_PROXY_SENTINEL")

    monkeypatch.setattr(lean, "_run", host_error)
    result = check(store)
    assert result["status"] == "ERROR"
    assert result["reason"] == "Formal check failed: OSError"
    assert "SENTINEL" not in json.dumps(result)
    assert "SENTINEL" not in (store.run_dir(RUN_ID) / result["artifact"]).read_text()


def test_replay_failure_cannot_be_overridden_by_compiler_success(store, scripted_tools, monkeypatch):
    def step(step):
        if not step.label.startswith("compile"):
            return {"status": "ERROR", "returncode": 1, "output": "rejected"}

    sandbox = Sandbox(monkeypatch, step=step)
    result = check(store)
    assert result["status"] == "ERROR"
    assert result["reason"] == "replay-0 did not complete successfully"
    assert sandbox.labels == ["compile-0", "replay-0"]  # Nothing is inspected after a failed replay.
    assert result["declarations"] == [] and not passed(result)


def test_compiler_failure_stops_before_later_modules_and_replay(store, scripted_tools, monkeypatch):
    sandbox = Sandbox(monkeypatch, step=lambda step: {"status": "ERROR", "returncode": 1, "output": "error"})
    result = check(store, submission({"First.lean": SOURCE, "Second.lean": SOURCE}))
    assert result["status"] == "ERROR"
    assert result["reason"] == "compile-0 did not complete successfully"
    assert sandbox.labels == ["compile-0"]
    assert [step["status"] for step in result["steps"]] == ["ERROR"]


@pytest.mark.parametrize("label", ["compile-0", "replay-0", "inspect"])
def test_running_out_of_memory_is_reported_as_a_limit_of_the_check(store, scripted_tools, monkeypatch, label):
    """Lean dying at its threshold is not a wrong proof; the receipt names the setting to raise."""
    crash = ("libc++abi: terminating due to uncaught exception of type lean::memory_exception: "
             "excessive memory consumption detected at 'interpreter'")
    sandbox = Sandbox(monkeypatch, step=lambda step: (
        {"status": "ERROR", "returncode": 134, "output": crash} if step.label == label else None))
    result = check(store, settings=LeanConfig(memory_mb=2048))
    assert result["status"] == "MEMORY_LIMIT" and not passed(result)
    assert result["reason"].startswith(f"{label}: Lean ran out of memory under the check's limits")
    assert "formalize.lean.memory_mb = 2048" in result["reason"] and "address_space_mb = 32768" in result["reason"]
    assert sandbox.labels[-1] == label and result["steps"][-1]["status"] == "MEMORY_LIMIT"
    assert result["declarations"] == []
    # An ordinary compiler error keeps its plain wording.
    Sandbox(monkeypatch, step=lambda step: {"status": "ERROR", "returncode": 1, "output": "error: unknown constant"})
    assert check(store)["reason"] == "compile-0 did not complete successfully"


def test_module_without_an_object_is_not_replayed(store, scripted_tools, monkeypatch):
    sandbox = Sandbox(monkeypatch, step=lambda step: {"status": "OK", "returncode": 0, "output": ""})
    result = check(store)
    assert result["status"] == "ERROR"
    assert "Compiler produced no object for a requested module" in result["reason"]
    assert sandbox.labels == ["compile-0"]


@pytest.mark.parametrize("output", [
    "not json",
    json.dumps([{"name": "other", "module": "Example", "type": "True", "axioms": []}]),
    json.dumps([]),
    json.dumps({"name": "target", "axioms": []}),
])
def test_inspector_must_report_exactly_the_requested_declarations(store, scripted_tools, monkeypatch, output):
    def step(step):
        if step.label == "inspect":
            return {"status": "OK", "returncode": 0, "output": output}

    Sandbox(monkeypatch, step=step)
    result = check(store)
    assert result["status"] == "ERROR"
    assert result["declarations"] == [] and not passed(result)


def test_one_unapproved_axiom_rejects_the_whole_submission(store, scripted_tools, monkeypatch):
    def step(step):
        if step.label == "inspect":
            return {"status": "OK", "returncode": 0, "output": json.dumps([
                {"name": "target", "module": "Example", "type": "True", "axioms": ["propext"]},
                {"name": "helper", "module": "Example", "type": "False", "axioms": ["sorryAx"]},
            ])}

    Sandbox(monkeypatch, step=step)
    result = check(store, submission(declarations=["target", "helper"]))
    assert result["status"] == "REJECTED"
    assert "unapproved axioms" in result["reason"]
    assert [item["name"] for item in result["declarations"]] == ["target", "helper"]


@pytest.mark.parametrize("kind", ["single", "total"])
def test_oversized_objects_interrupt_compilation_before_replay(store, scripted_tools, monkeypatch, kind):
    settings = LeanConfig(max_object_mb=1 if kind == "single" else 2,
                          max_total_object_mb=4 if kind == "single" else 1)

    def step(step):
        assert step.label == "compile-0"
        output = mounted(step.command, "/out")[0]
        size = 1_048_577 if kind == "single" else 786_432
        with (output / "Example.olean").open("wb") as stream:
            stream.truncate(size)
        if kind == "total":
            with (output / "temporary.bin").open("wb") as stream:
                stream.truncate(size)
        assert step.interrupted(), "Output limits must be checked while the compiler is running"
        return {"status": "CANCELLED", "returncode": -9, "output": ""}

    sandbox = Sandbox(monkeypatch, step=step)
    result = check(store, settings=settings)
    assert sandbox.labels == ["compile-0"]
    assert result["status"] == "OUTPUT_LIMIT"
    assert "total size limit" in result["reason"] if kind == "total" else "object exceeds" in result["reason"]
    assert result["steps"][0]["status"] == "OUTPUT_LIMIT"


def test_configured_large_objects_are_hashed_and_replayed(store, scripted_tools, monkeypatch):
    size = 17 * 1024 * 1024

    def step(step):
        assert "--fsize=20971520" in step.command
        if step.label.startswith("compile"):
            output = mounted(step.command, "/out")[0]
            with (output / "Example.olean").open("wb") as stream:
                stream.truncate(size)
            assert not step.interrupted()
            return {"status": "OK", "returncode": 0, "output": ""}

    sandbox = Sandbox(monkeypatch, step=step)
    result = check(store, settings=LeanConfig(max_object_mb=20, max_total_object_mb=20))
    assert result["status"] == "KERNEL_REPLAYED"
    assert sandbox.labels == ["compile-0", "replay-0", "inspect"]
    assert result["limits"]["max_object_mb"] == 20
    assert result["objects"][0]["size"] == size
    assert len(result["objects"][0]["sha256"]) == 64


# Time and cancellation.

def test_long_formal_timeout_still_shares_remaining_run_budget(store, scripted_tools, monkeypatch):
    def step(step):
        assert 0 < step.deadline - time.monotonic() <= 60

    sandbox = Sandbox(monkeypatch, step=step)
    result = check(store, settings=LeanConfig(timeout_seconds=1800), deadline_seconds=60)
    assert result["status"] == "KERNEL_REPLAYED"
    assert result["limits"]["seconds"] == 1800
    assert sandbox.labels == ["compile-0", "replay-0", "inspect"]
    # One deadline covers the whole check; a later step never gets a fresh allowance.
    assert len({step.deadline for step in sandbox.steps}) == 1


def test_configured_timeout_bounds_a_check_with_a_longer_run_budget(store, scripted_tools, monkeypatch):
    def step(step):
        assert 0 < step.deadline - time.monotonic() <= 120

    sandbox = Sandbox(monkeypatch, step=step)
    result = check(store, settings=LeanConfig(timeout_seconds=120), deadline_seconds=3600)
    assert result["status"] == "KERNEL_REPLAYED" and result["limits"]["seconds"] == 120
    assert sandbox.labels == ["compile-0", "replay-0", "inspect"]


@pytest.mark.parametrize("options", [
    {"deadline_seconds": 0}, {"deadline_seconds": -5}, {"cancelled": lambda: True},
])
def test_exhausted_budget_or_stopped_run_starts_nothing(store, scripted_tools, no_execution, options):
    result = check(store, **options)
    assert result["status"] == "UNAVAILABLE"
    assert "budget exhausted or run stopped" in result["reason"]
    assert not passed(result)


def test_cancellation_during_compilation_is_recorded_and_ends_the_check(store, scripted_tools, monkeypatch):
    stopped = []

    def step(step):
        assert not step.interrupted()
        stopped.append(True)
        assert step.interrupted(), "A stop request must reach the running compiler"
        return {"status": "CANCELLED", "returncode": -9, "output": ""}

    sandbox = Sandbox(monkeypatch, step=step)
    result = check(store, cancelled=lambda: bool(stopped))
    assert result["status"] == "CANCELLED"
    assert result["reason"] == "compile-0 did not complete successfully"
    assert sandbox.labels == ["compile-0"]
    assert result["steps"][0]["status"] == "CANCELLED"
    assert json.loads((store.run_dir(RUN_ID) / result["artifact"]).read_text())["status"] == "CANCELLED"
    assert not passed(result)


@pytest.mark.parametrize("label", ["replay-0", "inspect"])
def test_timeout_in_a_later_step_is_recorded_and_never_passes(store, scripted_tools, monkeypatch, label):
    def step(step):
        if step.label == label:
            return {"status": "TIMEOUT", "returncode": -9, "output": ""}

    sandbox = Sandbox(monkeypatch, step=step)
    result = check(store)
    assert result["status"] == "TIMEOUT"
    assert result["reason"] == f"{label} did not complete successfully"
    assert sandbox.labels[-1] == label
    assert result["declarations"] == [] and not passed(result)


@pytest.mark.parametrize("kind", ["symlink", "hardlink", "entry_count"])
def test_output_monitor_bounds_links_and_directory_entries(tmp_path, kind):
    output = tmp_path / "output"
    output.mkdir()
    original = tmp_path / "outside"
    original.write_bytes(b"outside")
    if kind == "symlink":
        (output / "object").symlink_to(original)
    elif kind == "hardlink":
        (output / "object").hardlink_to(original)
    else:
        for number in range(257):
            (output / f"file-{number}").touch()
    failure = _output_budget_error(output, 1024, 1024)
    assert failure is not None
    assert failure[0] == ("OUTPUT_LIMIT" if kind == "entry_count" else "ERROR")
    assert original.read_bytes() == b"outside"


def test_output_monitor_accepts_regular_objects_within_both_limits(tmp_path):
    (tmp_path / "Lib").mkdir()
    (tmp_path / "Lib/Lemmas.olean").write_bytes(b"x" * 600)
    (tmp_path / "Main.olean").write_bytes(b"x" * 400)
    assert _output_budget_error(tmp_path, 600, 1000) is None
    assert _output_budget_error(tmp_path, 599, 1000)[0] == "OUTPUT_LIMIT"
    assert _output_budget_error(tmp_path, 600, 999)[0] == "OUTPUT_LIMIT"


@pytest.mark.parametrize("cancelled,expected", [(lambda: False, "TIMEOUT"), (lambda: True, "CANCELLED")])
def test_formal_process_timeout_and_cancellation_are_recorded(tmp_path, cancelled, expected):
    result = _run([sys.executable, "-c", "import time; time.sleep(10)"], tmp_path, "bounded",
                  time.monotonic() + 0.15, cancelled)
    assert result["status"] == expected
    assert result["elapsed_seconds"] < 2
    assert result["returncode"] != 0


def test_formal_process_result_and_log_are_recorded(tmp_path):
    ok = _run([sys.executable, "-c", "print('checked')"], tmp_path, "ok", time.monotonic() + 20, lambda: False)
    assert (ok["status"], ok["returncode"], ok["output"].strip()) == ("OK", 0, "checked")
    assert (tmp_path / ok["log"]).read_text().strip() == "checked"
    assert ok["log_sha256"] == digest((tmp_path / "ok.log").read_text())
    failed = _run([sys.executable, "-c", "import sys; sys.stderr.write('refused'); sys.exit(3)"],
                  tmp_path, "failed", time.monotonic() + 20, lambda: False)
    assert (failed["status"], failed["returncode"], failed["output"]) == ("ERROR", 3, "refused")


def test_formal_process_output_is_bounded(tmp_path):
    script = "import sys\nwhile True:\n    sys.stdout.write('x' * 65536)\n    sys.stdout.flush()\n"
    result = _run([sys.executable, "-c", script], tmp_path, "noisy", time.monotonic() + 60, lambda: False)
    assert result["status"] == "OUTPUT_LIMIT"  # Stopped long before the deadline, by size alone.
    assert len(result["output"]) <= 1_000_000


def test_formal_process_does_not_inherit_the_host_environment(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "PRIVATE_KEY_SENTINEL")
    monkeypatch.setenv("HTTPS_PROXY", "http://PRIVATE_PROXY_SENTINEL")
    script = "import os; print(sorted(os.environ)); print(list(os.environ.values()))"
    result = _run([sys.executable, "-c", script], tmp_path, "environment",
                  time.monotonic() + 20, lambda: False)
    assert result["status"] == "OK"
    assert "SENTINEL" not in result["output"]
    assert "OPENAI_API_KEY" not in result["output"] and "HTTPS_PROXY" not in result["output"]


def test_formal_process_group_is_killed_with_its_children(tmp_path):
    marker = tmp_path / "child.pid"
    script = (
        "import os, subprocess, sys, time\n"
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
        f"with open({str(marker) + '.partial'!r}, 'w') as stream:\n"
        "    stream.write(str(child.pid))\n"
        f"os.replace({str(marker) + '.partial'!r}, {str(marker)!r})\n"
        "time.sleep(60)\n"
    )
    result = _run([sys.executable, "-c", script], tmp_path, "group", time.monotonic() + 60, marker.exists)
    assert result["status"] == "CANCELLED"
    child = int(marker.read_text())
    deadline = time.monotonic() + 10

    def gone():
        try:
            return Path(f"/proc/{child}/stat").read_text().rsplit(")", 1)[1].split()[0] == "Z"
        except OSError:
            return True

    while not gone() and time.monotonic() < deadline:
        time.sleep(0.05)
    assert gone(), "A grandchild of the checked process survived cancellation"


# Pure helpers.

def test_strip_comments_removes_nested_block_comments_and_keeps_lines():
    source = "a /- x /- sorry -/ y\n still comment -/ b\n/-- doc: admit -/\nc"
    stripped = strip_comments(source)
    assert stripped.split() == ["a", "b", "c"]
    assert stripped.count("\n") == source.count("\n")
    assert strip_comments("x /- never closed\nsorry").split() == ["x"]


def test_strip_comments_removes_line_comments_only_to_the_end_of_the_line():
    assert strip_comments("x -- sorry\ny --admit\nz") == "x \ny \nz"
    assert strip_comments("-- only a comment") == ""
    assert strip_comments("a - b") == "a - b"  # A single dash is an operator.


def test_strip_comments_blanks_string_literals_without_ending_them_at_escaped_quotes():
    assert strip_comments('f "sorry \\" still inside" g') == 'f "" g'
    assert strip_comments('"a -- not a comment" sorry') == '"" sorry'
    assert strip_comments('"/- not a comment" sorry') == '"" sorry'
    assert strip_comments('"never closed sorry') == '""'


def test_strip_comments_does_not_read_quotes_inside_comments_as_strings():
    assert strip_comments('-- say "hi\nsorry').split() == ["sorry"]
    assert strip_comments('/- " -/ sorry').split() == ["sorry"]


def test_source_scan_reports_placeholders_in_code_with_path_and_line():
    value = submission({
        "formal/Lemmas.lean": (
            "/- A block comment mentioning sorry and admit\n"
            "   /- nested: native_decide -/\n"
            "   axiom fake : False\n"
            "-/\n"
            "-- sorry in a line comment\n"
            'def note := "sorry, admit, native_decide"\n'
            "theorem helper : True := by\n"
            "  sorry\n"
        ),
        "formal/Main.lean": (
            "import Lemmas\n"
            "axiom shortcut : False\n"
            "theorem target : 2 + 2 = 4 := by native_decide\n"
            "theorem other : True := by\n"
            "  admit\n"
        ),
    }, module_root="formal")
    assert source_scan(value) == {"truncated": False, "placeholders": [
        {"path": "formal/Lemmas.lean", "token": "sorry", "line": 8},
        {"path": "formal/Main.lean", "token": "axiom", "line": 2},
        {"path": "formal/Main.lean", "token": "native_decide", "line": 3},
        {"path": "formal/Main.lean", "token": "admit", "line": 5},
    ]}


def test_source_scan_finds_qualified_axioms_and_ignores_longer_identifiers():
    value = submission({"Main.lean": (
        "private axiom hidden : False\n"
        "  protected axiom indented : False\n"
        "theorem no_sorry_here : True := trivial\n"
        "def admitted := 1\n"
        "def axiomatic := 2\n"
        "def native_decide_free := 3\n"
    )})
    assert source_scan(value)["placeholders"] == [
        {"path": "Main.lean", "token": "axiom", "line": 1},
        {"path": "Main.lean", "token": "axiom", "line": 2},
    ]
    assert source_scan(submission())["placeholders"] == []


@pytest.mark.parametrize("source,line", [
    ("/-- An assumption. -/\naxiom assumed : False\n", 2),
    ("theorem first : True := trivial\n\naxiom assumed : False\n", 3),
    ('def text := "first line\nsecond line"\ntheorem bad : False := sorry\n', 3),
])
def test_source_scan_line_numbers_survive_comments_blank_lines_and_multiline_strings(source, line):
    assert [item["line"] for item in source_scan(submission({"Main.lean": source}))["placeholders"]] == [line]


def test_source_scan_is_bounded():
    value = submission({"Main.lean": "theorem t : True := by sorry\n" * 201})
    scan = source_scan(value)
    assert scan["truncated"] is True and len(scan["placeholders"]) == 200
    assert scan["placeholders"][-1] == {"path": "Main.lean", "token": "sorry", "line": 200}


def test_submission_hash_binds_every_source_byte_the_module_root_and_the_declarations():
    files = {"formal/Lemmas.lean": "theorem helper : True := True.intro\n", "formal/Main.lean": SOURCE}
    base = submission(files, declarations=["target", "helper"], module_root="formal")
    same = submission(dict(files), declarations=["target", "helper"], module_root="formal")
    assert re.fullmatch(r"[a-f0-9]{64}", submission_hash(base))
    assert submission_hash(same) == submission_hash(base)
    # The receipt records this hash, so it cannot depend on the receipt.
    same.receipt = {"status": "KERNEL_REPLAYED", "submission_sha256": submission_hash(base)}
    assert submission_hash(same) == submission_hash(base)
    variants = {
        "byte in the first file": submission(
            files | {"formal/Lemmas.lean": files["formal/Lemmas.lean"] + " "},
            declarations=["target", "helper"], module_root="formal"),
        "byte in the last file": submission(
            files | {"formal/Main.lean": SOURCE.replace("True.intro", "trivial")},
            declarations=["target", "helper"], module_root="formal"),
        "file name": submission(
            {"formal/Lemmas.lean": files["formal/Lemmas.lean"], "formal/Other.lean": SOURCE},
            declarations=["target", "helper"], module_root="formal"),
        "file order": submission(dict(reversed(files.items())), declarations=["target", "helper"],
                                 module_root="formal"),
        "dropped file": submission({"formal/Main.lean": SOURCE}, declarations=["target", "helper"],
                                   module_root="formal"),
        "module root": submission(files, declarations=["target", "helper"], module_root=""),
        "dropped declaration": submission(files, declarations=["target"], module_root="formal"),
        "added declaration": submission(files, declarations=["target", "helper", "extra"],
                                        module_root="formal"),
        "declaration order": submission(files, declarations=["helper", "target"], module_root="formal"),
    }
    hashes = {name: submission_hash(value) for name, value in variants.items()}
    assert submission_hash(base) not in hashes.values()
    assert len(set(hashes.values())) == len(hashes)


@pytest.mark.parametrize("receipt,expected", [
    ({"status": "KERNEL_REPLAYED"}, True),
    (None, False), ({}, False), ({"declarations": [{"name": "target", "axioms": []}]}, False),
    ({"status": "REJECTED"}, False), ({"status": "ERROR"}, False), ({"status": "UNAVAILABLE"}, False),
    ({"status": "TIMEOUT"}, False), ({"status": "CANCELLED"}, False), ({"status": "OUTPUT_LIMIT"}, False),
    ({"status": "OK"}, False), ({"status": "kernel_replayed"}, False),
])
def test_only_a_kernel_replayed_receipt_passes(receipt, expected):
    assert passed(receipt) is expected


@pytest.mark.parametrize("present,missing", [
    ([], ["lean", "bwrap", "prlimit"]), (["prlimit"], ["lean", "bwrap"]), (["lean", "prlimit"], ["bwrap"]),
    (["lean", "bwrap"], ["prlimit"]),
])
def test_preflight_reports_what_is_missing_without_running_anything(tmp_path, monkeypatch, present, missing):
    monkeypatch.setattr(lean.shutil, "which", lambda name: f"/usr/bin/{name}" if name in present else None)
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: pytest.fail("Must not execute"))
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: pytest.fail("Must not execute"))
    status = preflight(LeanConfig(library_paths=["library"]), tmp_path)
    assert status["available"] is False and status["lean_version"] is None
    assert status["missing"] == missing and status["libraries"] == 1
    assert all(name in status["reason"] for name in missing)
    assert "no unsandboxed fallback" in status["reason"]


def test_preflight_only_asks_the_toolchain_for_its_prefix_and_version(tmp_path, monkeypatch):
    toolchain = tmp_path / "trusted"
    (toolchain / "bin").mkdir(parents=True)
    (tmp_path / "library").mkdir()
    commands = []

    def run(command, **kwargs):
        commands.append(command)
        return SimpleNamespace(stdout=f"{toolchain}\n" if command[-1] == "--print-prefix" else "Lean fixture\n")

    monkeypatch.setattr(lean.shutil, "which", lambda name: str(toolchain / "bin" / name))
    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: pytest.fail("Must not execute"))
    settings = LeanConfig(command="lean4", library_paths=["library"])
    status = preflight(settings, tmp_path)
    assert status["available"] is False and "leanchecker" in status["reason"]
    (toolchain / "bin/leanchecker").touch()
    status = preflight(settings, tmp_path)
    assert status == {"available": True, "lean_version": "Lean fixture", "libraries": 1,
                      "missing": [], "reason": None}
    launcher = str(toolchain / "bin/lean4")
    assert {tuple(command) for command in commands} == {(launcher, "--print-prefix"), (launcher, "--version")}
    assert sorted(path.name for path in tmp_path.iterdir()) == ["library", "trusted"]  # Nothing was written.


@pytest.mark.parametrize("kind", ["missing_library", "library_is_a_file", "toolchain_error"])
def test_preflight_is_unavailable_when_toolchain_or_libraries_cannot_be_resolved(tmp_path, monkeypatch, kind):
    toolchain = tmp_path / "trusted"
    (toolchain / "bin").mkdir(parents=True)
    (toolchain / "bin/leanchecker").touch()
    if kind == "library_is_a_file":
        (tmp_path / "library").write_text("not a directory")

    def run(command, **kwargs):
        if kind == "toolchain_error":
            raise subprocess.CalledProcessError(1, command, stderr="PRIVATE_HOST_PATH_SENTINEL")
        return SimpleNamespace(stdout=str(toolchain))

    monkeypatch.setattr(lean.shutil, "which", lambda name: str(toolchain / "bin" / name))
    monkeypatch.setattr(subprocess, "run", run)
    status = preflight(LeanConfig(library_paths=["library"]), tmp_path)
    assert status["available"] is False and status["missing"] == []
    assert "Cannot resolve the configured Lean toolchain" in status["reason"]
    assert "SENTINEL" not in json.dumps(status)
