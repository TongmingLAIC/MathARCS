"""The controller's own Lean check of a frozen submission: compile, kernel replay, inspect.

Nothing an agent reports enters this result. Sources are compiled in a network-free
sandbox, replayed by ``leanchecker`` and inspected for the theorem's elaborated type and
the axioms it depends on. No Lake hooks, no dependency downloads, no unsandboxed
fallback. Prebuilt libraries and the Lean kernel are trusted. Whether the formal
statement says what the informal problem says remains a separate, human-auditable question.
"""

import hashlib
import json
import os
import re
import shutil
import signal
import stat
import subprocess
import tempfile
import time
from pathlib import Path

from matharcs.config import LeanConfig
from matharcs.models import FormalSubmission, digest, now
from matharcs.storage.core import Store, atomic_write, json_text
from matharcs.telemetry.activity import controller_activity

IDENTIFIER = r"[A-Za-z_][A-Za-z_0-9']*"
MODULE = re.compile(rf"{IDENTIFIER}(?:\.{IDENTIFIER})*")
ALLOWED_AXIOMS = {"propext", "Classical.choice", "Quot.sound"}
# How Lean dies at its -M threshold or at the address-space ceiling.
OUT_OF_MEMORY = re.compile(r"excessive memory consumption detected|std::bad_alloc|Cannot allocate memory")


class FormalCheckError(ValueError):
    """Controller-authored diagnostics safe to expose without host exception details."""


def _output_budget_error(output, max_object_bytes, max_total_bytes):
    """Bound generated files during compilation, including unexpected temporary files."""
    total = 0
    for count, path in enumerate(output.rglob("*"), start=1):
        if count > 256:
            return "OUTPUT_LIMIT", "Compiler output exceeds the file/directory count limit"
        try:
            info = path.lstat()
        except FileNotFoundError:
            # The compiler may atomically replace temporary output during a poll.
            continue
        if stat.S_ISDIR(info.st_mode):
            continue
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            return "ERROR", "Unexpected linked or special file in compiler output"
        if info.st_size > max_object_bytes:
            return "OUTPUT_LIMIT", "Compiler object exceeds the configured size limit"
        total += info.st_size
        if total > max_total_bytes:
            return "OUTPUT_LIMIT", "Compiler output exceeds the configured total size limit"
    return None


def _run(command, directory, name, deadline, cancelled):
    """Bound all subprocess output and kill the entire process group on every exit."""
    log = directory / f"{name}.log"
    started = time.monotonic()
    reason = None
    with log.open("wb") as stream:
        process = subprocess.Popen(
            command, stdout=stream, stderr=stream, start_new_session=True,
            env={"PATH": os.defpath, "LANG": "C.UTF-8"},
        )
        try:
            while process.poll() is None:
                if cancelled():
                    reason = "CANCELLED"
                    break
                if time.monotonic() >= deadline:
                    reason = "TIMEOUT"
                    break
                if os.fstat(stream.fileno()).st_size > 1_000_000:
                    reason = "OUTPUT_LIMIT"
                    break
                time.sleep(0.03)
        finally:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            process.wait()
    if log.stat().st_size > 1_000_000:
        reason = reason or "OUTPUT_LIMIT"
    with log.open("rb") as stream:
        log_hash = hashlib.file_digest(stream, "sha256").hexdigest()
    with log.open("rb") as stream:
        output = stream.read(1_000_000)
    return {
        "status": reason or ("OK" if process.returncode == 0 else "ERROR"),
        "returncode": process.returncode, "elapsed_seconds": round(time.monotonic() - started, 3),
        "log": log.name, "log_sha256": log_hash,
        "output": output.decode("utf-8", errors="replace"),
    }


# `sorry'` and `x.admit` are ordinary identifiers; `sorryAx` is caught by the kernel's axiom list.
PLACEHOLDER = re.compile(
    r"(?<![\w'.])(?P<term>sorry|admit|native_decide)(?![\w'])"
    r"|^[ \t]*(?:@\[[^\]\n]*\][ \t]*)?(?:(?:private|protected|noncomputable|unsafe)[ \t]+)*(?P<axiom>axiom)\b",
    re.M,
)
CHAR_LITERAL = re.compile(r"'(?:\\(?:x[0-9a-fA-F]{2}|u\{[0-9a-fA-F]+\}|.)|[^'\\\n])'")


def strip_comments(source: str) -> str:
    """Blank out Lean comments and literals, keeping every newline so line numbers survive."""
    out, index, depth, length = [], 0, 0, len(source)
    while index < length:
        pair, char = source[index:index + 2], source[index]
        if depth:
            if pair == "/-":
                depth, index = depth + 1, index + 2
            elif pair == "-/":
                depth, index = depth - 1, index + 2
            else:
                out.append("\n" if char == "\n" else " ")
                index += 1
        elif pair == "/-":
            depth, index = 1, index + 2
        elif pair == "--":
            end = source.find("\n", index)
            index = length if end < 0 else end
        elif char == '"':
            begin = index
            index += 1
            while index < length and source[index] != '"':
                index += 2 if source[index] == "\\" else 1
            index += 1
            out.append('""' + "\n" * source.count("\n", begin, index))
        elif char == "'" and not (index and (source[index - 1].isalnum() or source[index - 1] in "_'")):
            # A character literal such as '"' must not open a string; a prime after a name is a name.
            literal = CHAR_LITERAL.match(source, index)
            if literal:
                out.append("''")
                index = literal.end()
            else:
                out.append(char)
                index += 1
        else:
            out.append(char)
            index += 1
    return "".join(out)


def source_scan(submission: FormalSubmission) -> dict:
    """A cheap textual hint only. The axiom listing of the kernel check is authoritative."""
    found = []
    for item in submission.files:
        code = strip_comments(item.content)
        for match in PLACEHOLDER.finditer(code):
            group = "term" if match.group("term") else "axiom"
            found.append({"path": item.path, "token": match.group(group),
                          "line": code.count("\n", 0, match.start(group)) + 1})
    return {"placeholders": found[:200], "truncated": len(found) > 200}


def integrity_error(submission: FormalSubmission) -> str | None:
    """The recorded size and hash of every source must still describe its bytes."""
    for item in submission.files:
        data = item.content.encode("utf-8")
        if len(data) != item.size or digest(item.content) != item.sha256:
            return f"Submitted source no longer matches its recorded hash: {item.path[:200]}"
    return None


def submission_hash(submission: FormalSubmission) -> str:
    return digest(json_text([submission.module_root, submission.declarations,
                             [[item.path, item.sha256] for item in submission.files]]))


def preflight(settings: LeanConfig, root: Path) -> dict:
    """Can this machine mechanically check a submission? Never runs submitted code."""
    missing = []
    lean = shutil.which(settings.command)
    tools = {"lean": lean, "bwrap": shutil.which("bwrap"), "prlimit": shutil.which("prlimit")}
    missing += [name for name, path in tools.items() if not path]
    result = {"available": False, "lean_version": None, "libraries": len(settings.library_paths),
              "missing": missing, "reason": None}
    if missing:
        result["reason"] = (
            "The independent Lean check needs " + ", ".join(missing) + " on PATH. Install a Lean 4 "
            "toolchain (elan), bubblewrap and util-linux; there is no unsandboxed fallback."
        )
        return result
    try:
        prefix = subprocess.run([lean, "--print-prefix"], capture_output=True, text=True,
                                timeout=10, check=True).stdout.strip()
        toolchain = Path(prefix).resolve(strict=True)
        if not (toolchain / "bin" / "leanchecker").is_file():
            result["reason"] = "This Lean toolchain has no leanchecker for independent kernel replay"
            return result
        result["lean_version"] = subprocess.run(
            [lean, "--version"], capture_output=True, text=True, timeout=10, check=True
        ).stdout.strip()
        for path in settings.library_paths:
            if not (Path(root) / path).resolve(strict=True).is_dir():
                raise OSError
    except (OSError, subprocess.SubprocessError):
        result["reason"] = "Cannot resolve the configured Lean toolchain or prebuilt library paths"
        return result
    result["available"] = True
    return result


def check_submission(store: Store, run_id: str, settings: LeanConfig, submission: FormalSubmission, *,
                     problem_sha256: str | None = None, deadline_seconds: float | None = None,
                     cancelled=lambda: False) -> dict:
    """Compile, replay and inspect exactly the submitted bytes; return a durable receipt."""
    run_root = store.run_dir(run_id)
    receipt = {
        "status": "UNAVAILABLE", "checked_at": now(), "submission_sha256": submission_hash(submission),
        "problem_sha256": problem_sha256,
        "request": {"files": [item.path for item in submission.files],
                    "declarations": submission.declarations, "module_root": submission.module_root},
        "sources": [], "steps": [], "declarations": [], "source_scan": source_scan(submission),
        "statement_alignment": "NOT_CERTIFIED",
        "limits": {"seconds": settings.timeout_seconds, "memory_mb": settings.memory_mb,
                   "address_space_mb": settings.address_space_mb, "thread_stack_kb": 65536,
                   "max_object_mb": settings.max_object_mb,
                   "max_total_object_mb": settings.max_total_object_mb,
                   "threads": 1, "memory_scope": "Lean internal threshold plus per-process RLIMIT_AS; not measured RSS or host-wide RAM"},
        "scope": "Requested theorem declarations only; imported libraries and the Lean kernel are trusted. "
                 "No independent kernel implementation or natural-language equivalence check.",
    }

    def unavailable(reason):
        receipt["reason"] = reason
        return receipt

    damaged = integrity_error(submission)
    if damaged:
        return unavailable(damaged)
    sources = {item.path: item for item in submission.files}
    if len(sources) != len(submission.files):
        return unavailable("Each Lean source may be submitted only once")
    modules, relative_files = [], []
    module_root = submission.module_root.strip("/")
    if module_root and not re.fullmatch(rf"{IDENTIFIER}(?:/{IDENTIFIER})*", module_root):
        return unavailable("Module root must be a plain directory path relative to the workspace")
    for path in sources:
        relative = path
        if module_root:
            if not relative.startswith(module_root + "/"):
                return unavailable("Every submitted Lean source must be inside the selected module root")
            relative = relative[len(module_root) + 1:]
        module = relative.removesuffix(".lean").replace("/", ".")
        if not path.endswith(".lean") or not MODULE.fullmatch(module):
            return unavailable("Only Lean files with plain module names can be checked")
        if module.split(".")[0] in {"Init", "Lean", "Std", "Mathlib", "Aesop", "Batteries", "MathARCSInspector"}:
            return unavailable("Submitted module would shadow a trusted library or the inspector")
        modules.append(module)
        relative_files.append(relative)
        receipt["sources"].append({"path": path, "module": module, "sha256": sources[path].sha256})
    if any(not MODULE.fullmatch(name) for name in submission.declarations):
        return unavailable("Use distinct qualified theorem names with plain identifiers")
    lean, bwrap, prlimit = (shutil.which(settings.command), shutil.which("bwrap"), shutil.which("prlimit"))
    if not lean or not bwrap or not prlimit:
        return unavailable("Lean, bubblewrap and prlimit are required; no unsandboxed fallback")
    try:
        prefix = subprocess.run([lean, "--print-prefix"], capture_output=True, text=True,
                                timeout=5, check=True).stdout.strip()
        toolchain = Path(prefix).resolve(strict=True)
        if not (toolchain / "bin" / "leanchecker").is_file():
            return unavailable("This toolchain has no leanchecker for independent kernel replay")
        version = subprocess.run([lean, "--version"], capture_output=True, text=True,
                                 timeout=5, check=True).stdout.strip()
        libraries = [(store.root / p).resolve(strict=True) for p in settings.library_paths]
        if any(not p.is_dir() for p in libraries):
            return unavailable("Configured prebuilt Lean libraries must be directories")
        # Compiled output is first on the search path, so a submitted top-level module must
        # not carry the name of anything the toolchain or a configured library provides.
        provided = {entry.name.split(".")[0] for library in [*libraries, toolchain / "lib" / "lean"]
                    if library.is_dir() for entry in library.iterdir()}
        if any(module.split(".")[0] in provided for module in modules):
            return unavailable("Submitted module would shadow a trusted library or the inspector")
    except (OSError, subprocess.SubprocessError):
        return unavailable("Cannot resolve the configured Lean toolchain or prebuilt libraries")
    receipt["lean_version"] = version
    max_object_bytes = settings.max_object_mb * 1024 * 1024
    max_total_bytes = settings.max_total_object_mb * 1024 * 1024
    inspector = Path(__file__).with_name("lean_inspector.lean").read_text()
    receipt["inspector_sha256"] = digest(inspector)
    key = digest(json_text([receipt["submission_sha256"], receipt["problem_sha256"], receipt["request"],
                           version, receipt["inspector_sha256"], receipt["checked_at"]]))
    directory = run_root / "formal" / "checks" / key
    directory.mkdir(parents=True, exist_ok=True)
    limit = settings.timeout_seconds if deadline_seconds is None else min(settings.timeout_seconds, deadline_seconds)
    deadline = time.monotonic() + limit
    if limit <= 0 or cancelled():
        return unavailable("Formal check budget exhausted or run stopped")
    try:
        with tempfile.TemporaryDirectory(prefix="matharcs-formal-") as temporary:
            root = Path(temporary)
            inputs, output = root / "inputs", root / "output"
            inputs.mkdir()
            output.mkdir()
            for path, relative in zip(sources, relative_files, strict=True):
                destination = inputs / relative
                destination.parent.mkdir(parents=True, exist_ok=True)
                destination.write_text(sources[path].content)
            (inputs / "MathARCSInspector.lean").write_text(inspector)

            def command(args, writable):
                base = [prlimit, f"--as={settings.address_space_mb * 1024 * 1024}",
                        f"--fsize={max_object_bytes}", "--nofile=256", "--", bwrap,
                        "--unshare-all", "--die-with-parent", "--new-session", "--clearenv",
                        "--setenv", "PATH", "/lean/bin:/usr/bin:/bin",
                        "--setenv", "LEAN_NUM_THREADS", "1",
                        "--setenv", "LEAN_STACK_SIZE_KB", "65536",
                        "--setenv", "LEAN_PATH", ":".join(["/out", *[f"/lib{i}" for i in range(len(libraries))]]),
                        "--ro-bind", str(toolchain), "/lean"]
                for system in ("/usr", "/lib", "/lib64", "/bin"):
                    if Path(system).exists():
                        base += ["--ro-bind", system, system]
                for number, library in enumerate(libraries):
                    base += ["--ro-bind", str(library), f"/lib{number}"]
                base += ["--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp",
                         "--ro-bind", str(inputs), "/src",
                         "--bind" if writable else "--ro-bind", str(output), "/out",
                         "--chdir", "/src", *args]
                return base

            def execute(args, label, writable=False):
                output_error = None

                def interrupted():
                    nonlocal output_error
                    if cancelled():
                        return True
                    if writable:
                        output_error = _output_budget_error(output, max_object_bytes, max_total_bytes)
                    return output_error is not None

                stage = "formal_compile" if label.startswith("compile-") else (
                    "formal_replay" if label.startswith("replay-") else "formal_inspect")
                with controller_activity(run_root, stage) as operation:
                    result = _run(command(args, writable), directory, label, deadline, interrupted)
                    if writable:
                        output_error = output_error or _output_budget_error(output, max_object_bytes, max_total_bytes)
                    if output_error:
                        result["status"] = output_error[0]
                    elif result["status"] == "ERROR" and OUT_OF_MEMORY.search(result["output"]):
                        # Say that a limit of this check stopped Lean: neither the author nor
                        # the user can tell that from "did not complete".
                        result["status"] = "MEMORY_LIMIT"
                        output_error = ("MEMORY_LIMIT", (
                            f"{label}: Lean ran out of memory under the check's limits "
                            f"(formalize.lean.memory_mb = {settings.memory_mb}, address_space_mb = "
                            f"{settings.address_space_mb}). Importing all of Mathlib alone needs about "
                            "6 GB: raise the limits in config.yaml, or import less and lighten the proof"))
                    if result["status"] != "OK":
                        operation.set_status("cancelled" if cancelled() else "failed")
                receipt["steps"].append({k: v for k, v in result.items() if k != "output"} | {"argv": args})
                if result["status"] != "OK":
                    receipt.update(status=result["status"], reason=output_error[1] if output_error
                                   else f"{label} did not complete successfully")
                return result

            for index, (relative, module) in enumerate(zip(relative_files, modules, strict=True)):
                (output / relative).parent.mkdir(parents=True, exist_ok=True)
                result = execute(["/lean/bin/lean", "-j", "1", "-s", "65536", "-M", str(settings.memory_mb),
                                  "-o", "/out/" + relative.removesuffix(".lean") + ".olean", relative],
                                 f"compile-{index}", True)
                if result["status"] != "OK":
                    return receipt
            # A metaprogram may have written arbitrary files to /out. Only the exact
            # expected regular object files may enter the fresh inspection sandbox.
            frozen = root / "checked"
            frozen.mkdir()
            allowed = {
                module.replace(".", "/") + suffix for module in modules
                for suffix in (".olean", ".olean.private", ".olean.server")
            }
            # Lean's module system also emits compiler IR and its signature.
            # These are not theorem objects: validate and record them, but keep
            # them out of the fresh kernel/inspection sandbox. Never admit an
            # arbitrary sidecar or another module's files by extension alone.
            auxiliary = {
                module.replace(".", "/") + suffix for module in modules
                for suffix in (".ir", ".ir.sig")
            }
            receipt["objects"] = []
            receipt["compiler_auxiliary"] = []
            for path in output.rglob("*"):
                info = path.lstat()
                if stat.S_ISDIR(info.st_mode):
                    continue
                relative = path.relative_to(output).as_posix()
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    raise FormalCheckError("Unexpected linked or special file in compiler output")
                if relative not in allowed | auxiliary:
                    # Only a bounded output-relative name is shown, never a host path.
                    raise FormalCheckError(f"Unexpected compiler output file: {relative[:160]!r}")
                if info.st_size > max_object_bytes:
                    raise FormalCheckError("Compiler object exceeds size limit")
                if relative in auxiliary:
                    with path.open("rb") as stream:
                        sha = hashlib.file_digest(stream, "sha256").hexdigest()
                    receipt["compiler_auxiliary"].append({
                        "path": relative, "size": info.st_size, "sha256": sha,
                        "disposition": "EXCLUDED_FROM_REPLAY",
                    })
                    continue
                target = frozen / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(path, target, follow_symlinks=False)
                with target.open("rb") as stream:
                    sha = hashlib.file_digest(stream, "sha256").hexdigest()
                receipt["objects"].append({"path": relative, "size": info.st_size, "sha256": sha})
            if any(not (frozen / (m.replace(".", "/") + ".olean")).is_file() for m in modules):
                raise FormalCheckError("Compiler produced no object for a requested module")
            output = frozen
            for index, module in enumerate(modules):
                result = execute(["/lean/bin/leanchecker", module], f"replay-{index}")
                if result["status"] != "OK":
                    return receipt
            result = execute(["/lean/bin/lean", "-j", "1", "-s", "65536", "-M", str(settings.memory_mb),
                              "--run", "MathARCSInspector.lean", *modules, "--", *submission.declarations],
                             "inspect")
            if result["status"] != "OK":
                return receipt
            declarations = json.loads(result["output"])
            if not isinstance(declarations, list) or [d.get("name") for d in declarations] != submission.declarations:
                raise FormalCheckError("Inspector returned mismatched declarations")
            receipt["declarations"] = declarations
            if any(set(d["axioms"]) - ALLOWED_AXIOMS for d in declarations):
                receipt.update(status="REJECTED", reason="Selected theorems depend on unapproved axioms or placeholders")
            else:
                receipt["status"] = "KERNEL_REPLAYED"
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        detail = str(error) if isinstance(error, FormalCheckError) else type(error).__name__
        receipt.update(status="ERROR", reason=f"Formal check failed: {detail}")
    finally:
        receipt["artifact"] = str((directory / "receipt.json").relative_to(run_root))
        atomic_write(directory / "receipt.json", json_text(receipt))
    return receipt


def passed(receipt: dict | None) -> bool:
    """Compiled, replayed by the kernel checker, and free of non-standard axioms."""
    return bool(receipt) and receipt.get("status") == "KERNEL_REPLAYED"


def kernel_checked(submission: FormalSubmission | None) -> bool:
    """A passing receipt that was issued for exactly these source bytes."""
    return bool(
        submission is not None and passed(submission.receipt)
        and integrity_error(submission) is None
        and submission.receipt.get("submission_sha256") == submission_hash(submission)
    )
