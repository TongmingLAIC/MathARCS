"""Deterministic reader handoffs and explicitly transformed public text exports.

No model calls, compilation, evidence upgrades or mutation of frozen reports.
Original receipts apply to original bytes only, never to a redacted derivative.
"""

from __future__ import annotations

import hashlib
import html
import ipaddress
import json
import re
from collections import Counter
from pathlib import PurePosixPath
from urllib.parse import quote

from matharcs.models import digest
from matharcs.storage.core import json_text

VERSION = "reader-handoff-v4"
PUBLIC_VERSION = "public-text-export-v1"


def _md(value):
    value = html.escape(str(value), quote=False).replace("\n", " ").replace("\r", "")
    return re.sub(r"([\\`*_$\[\]#!|])", r"\\\1", value).replace(r"\[", "&#91;").replace(r"\]", "&#93;")


def _link(path):
    return "../materials/" + quote(path, safe="/-._~")


def build(run, materials):
    """A derived entry point for readers. Inputs are authenticated by the caller."""
    from matharcs.organize.brief import render

    context = run.organization_context
    if context is None:
        raise ValueError("A handoff requires a frozen organization context")
    paths = sorted(item.path for item, _ in materials)
    lean = [path for path in paths if path.endswith(".lean")]
    index = {
        "version": VERSION, "source_run_id": context.source_run_id,
        "source_sha256": context.source_sha256, "problem_sha256": context.problem_sha256,
        "evidence": context.evidence, "materials": paths, "lean_sources": lean,
        "omitted": context.omitted, "limitations": context.limitations,
        "scope": "A reading guide derived from frozen records. It verifies nothing by itself.",
    }
    files = {"handoff/index.json": json_text(index).encode(),
             "handoff/check_files.py": _CHECK_FILES.encode()}
    for language in ("zh", "en"):
        files[f"handoff/START_HERE.{language}.md"] = _entry(run, index, language, render).encode()
    return files


def _entry(run, index, language, render):
    def tr(cn, en):
        return cn if language == "zh" else en

    title = _md(run.problem.title if run.problem else index["source_run_id"])
    sections = [
        f"# {tr('阅读入口', 'Start here')}: {title}",
        tr("先读同目录上一级的论文稿（`report.zh.md` / `report.en.md` 及对应 PDF），再按下面的顺序核对证据。",
           "Read the manuscript one level up (`report.en.md` / `report.zh.md` and the PDFs), then "
           "check the evidence in the order below."),
        render(run, language).strip(),
        tr("## 建议的检查顺序", "## Suggested order of checking"),
        tr("1. 对照原问题逐条核对论文中的主定理陈述。\n2. 若有 Lean 源码：先读主定理的 Lean 陈述，确认它与原问题一致；"
           "再在自己的环境中重新编译所列源码。\n3. 逐步审读非形式证明，尤其是主管审查意见中提到的环节。\n4. 独立检索已有文献，判断结果是否已知。",
           "1. Compare the main theorem in the manuscript with the original problem, clause by clause.\n"
           "2. If Lean sources exist: read the main theorem's Lean statement and confirm it says what "
           "the problem says; then recompile the listed sources in your own environment.\n"
           "3. Read the informal proof step by step, especially the steps the supervisor's reviews mention.\n"
           "4. Search the literature yourself to judge whether the result is already known."),
    ]
    if index["lean_sources"]:
        sections += [tr("## Lean 源码", "## Lean sources")]
        sections += [f"- [{_md(path)}]({_link(path)})" for path in index["lean_sources"]]
    sections += [tr("## 全部材料", "## All materials")]
    sections += [f"- [{_md(path)}]({_link(path)})" for path in index["materials"]]
    if index["omitted"]:
        sections += [tr("## 未收录的材料", "## Material not included")]
        sections += ["- " + _md(value) for value in index["omitted"]]
    sections += [
        tr("## 完整性检查", "## Integrity check"),
        tr("在解压后的目录中运行 `python handoff/check_files.py`，可核对各文件字节与清单一致。这不验证数学，也不认证新颖性。",
           "Run `python handoff/check_files.py` in the extracted directory to compare every file "
           "with the manifest. This verifies bytes, not mathematics or novelty."),
        tr("公开分享请使用独立的脱敏文本包；原始材料包保留原始字节，可能包含本机路径。脱敏后的源码不继承原始 Lean 回执。",
           "Use the separate sanitized text bundle for public sharing. The original bundle preserves "
           "bytes and may contain local paths. Redacted sources do not inherit the original Lean receipt."),
    ]
    return "\n\n".join(sections) + "\n"


_CHECK_FILES = '''"""Check exported bytes only; never execute supplied research or build scripts."""
import hashlib
import json
from pathlib import Path

root = Path(__file__).resolve().parent.parent
manifest = json.loads((root / "handoff/files.json").read_text(encoding="utf-8"))
failures = []
for entry in manifest["files"]:
    relative = Path(entry["path"])
    target = root / relative
    if relative.is_absolute() or ".." in relative.parts or any(
        path.is_symlink() for path in [target, *target.parents] if path != root.parent
    ) or not target.is_file():
        failures.append(str(relative))
        continue
    if target.stat().st_size != entry["size"] or hashlib.sha256(target.read_bytes()).hexdigest() != entry["sha256"]:
        failures.append(str(relative))
if failures:
    raise SystemExit("File integrity check failed: " + ", ".join(failures))
print("All listed file hashes match. This does not verify mathematics or certify novelty.")
'''


def file_manifest(files):
    return json_text({"version": VERSION, "scope": "Listed bytes only; the manifest is not a signature or a proof.",
                      "files": [{"path": path, "size": len(data), "sha256": hashlib.sha256(data).hexdigest()}
                                for path, data in sorted(files.items()) if path != "handoff/files.json"]}).encode()


_REDACTIONS = [
    ("private_key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----", re.S)),
    ("home_path", re.compile(r"(?:/(?:home|Users)/[^\s<>\"'`)\],;]+|/root(?:/[^\s<>\"'`)\],;]*)?|[A-Za-z]:[\\/](?:Users|Documents and Settings)[\\/][^\s<>\"'`)\],;]+)")),
    ("encoded_home_path", re.compile(r"(?i)(?:%2f(?:home|users)%2f|[A-Z]%3a%5cusers%5c)[^\s<>\"'`)\],;]+")),
    ("email", re.compile(r"\b[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+\b")),
    ("api_token", re.compile(r"\b(?:sk-(?:proj-)?[A-Za-z0-9_-]{16,}|gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})\b")),
    ("jwt", re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b")),
    ("authorization", re.compile(r"(?i)\b(?:Bearer|Basic)\s+[A-Za-z0-9+/_.=-]{8,}")),
    ("url_credentials", re.compile(r"(?i)(?:https?|socks5h?)://[^\s/@]+:[^\s/@]+@[^\s<>\"'`]+")),
    ("url_token", re.compile(r"(?i)([?&](?:token|key|api_key|access_token|auth|signature)=)[^\s&<>\"'`]+")),
    ("secret_assignment", re.compile(r"(?im)\b(?:access_token|refresh_token|id_token|api_key|openai_api_key|authorization|password|client_secret|account_id|chatgpt_account_id)\b[\"']?\s*[:=]\s*[\"']?[^\s\"',;}]+")),
]
_IPV4 = re.compile(r"(?<![\w.])(?:\d{1,3}\.){3}\d{1,3}(?![\w.])")
_IPV6 = re.compile(r"(?<![\w:])(?:[A-Fa-f0-9]{0,4}:){2,}[A-Fa-f0-9:.]*(?:%[A-Za-z0-9_-]+)?(?![\w:])")
_SECRET_KEYS = re.compile(r"(?i)(?:token|password|secret|credential|api.?key|authorization|cookie|account.?id|subscription|plan_type)")


def sanitize(value, counts=None):
    """Redact supported personal/credential patterns, retaining no secret previews."""
    counts = Counter() if counts is None else counts
    for category, pattern in _REDACTIONS:
        value, number = pattern.subn("REDACTED_" + category.upper(), value)
        counts[category] += number
    def private_ip(match):
        try:
            address = ipaddress.ip_address(match[0].split("%", 1)[0])
        except ValueError:
            return match[0]
        if address.is_private or address.is_loopback or address.is_link_local:
            counts["private_ip"] += 1
            return "REDACTED_PRIVATE_IP"
        return match[0]
    value = _IPV4.sub(private_ip, value)
    value = _IPV6.sub(private_ip, value)
    return value, {key: count for key, count in counts.items() if count}


def _sanitize_json(value, counts):
    if isinstance(value, dict):
        result = {}
        for key, child in value.items():
            clean_key = sanitize(key, counts)[0]
            if clean_key in result:
                raise ValueError("Public export cannot safely preserve colliding sanitized JSON keys")
            if _SECRET_KEYS.search(key):
                result[clean_key] = "REDACTED_PRIVATE_FIELD"
                counts["private_field"] += 1
            else:
                result[clean_key] = _sanitize_json(child, counts)
        return result
    if isinstance(value, list):
        return [_sanitize_json(item, counts) for item in value]
    return sanitize(value, counts)[0] if isinstance(value, str) else value


def public_files(originals):
    """Produce bounded text derivatives; never copy opaque PDFs or arbitrary binaries."""
    from matharcs.organize.workflow import EXTENSIONS, PRIVATE_NAMES

    result, entries, omitted = {}, [], []
    mapping = {}
    for path in originals:
        clean = sanitize(path)[0]
        mapping[path] = clean
        if clean in mapping.values() and list(mapping.values()).count(clean) > 1:
            raise ValueError("Public export cannot safely preserve colliding sanitized paths")
    for path, data in originals.items():
        destination = mapping[path]
        basename = PurePosixPath(path).name
        identity = {"path": destination, "original_path_sha256": digest(path),
                    "original_sha256": hashlib.sha256(data).hexdigest()}
        if path == "handoff/files.json":
            continue  # Regenerate against derivative bytes below.
        if (basename.casefold() in PRIVATE_NAMES or basename.startswith(".")
                or any(part.casefold() in {"auth", "credentials", "codex-home", "sessions", ".env"}
                       for part in PurePosixPath(path).parts)
                or (PurePosixPath(path).suffix.lower() not in EXTENSIONS and basename != "lean-toolchain")):
            omitted.append({**identity, "reason": "Private name or non-text/unsupported format; original PDFs are deliberately omitted."})
            continue
        try:
            text = data.decode("utf-8")
            if "\0" in text:
                raise UnicodeError("binary")
        except UnicodeError:
            omitted.append({**identity, "reason": "Not plain UTF-8 text"})
            continue
        counts = Counter()
        if path.endswith(".json"):
            try:
                sanitized = _sanitize_json(json.loads(text), counts)
                if any(counts.values()):
                    text = json_text(sanitized)
            except json.JSONDecodeError:
                omitted.append({**identity, "reason": "Invalid JSON cannot be safely transformed"})
                continue
        else:
            text = sanitize(text, counts)[0]
        if re.search(r"-----BEGIN [A-Z ]*PRIVATE KEY-----", text):
            omitted.append({**identity, "reason": "Incomplete private-key material could not be safely transformed"})
            continue
        for old, new in mapping.items():
            if old != new:
                text = text.replace(quote(old, safe="/-._~"), quote(new, safe="/-._~"))
        transformed = text.encode()
        result[destination] = transformed
        entries.append({**identity, "export_sha256": hashlib.sha256(transformed).hexdigest(),
                        "size": len(transformed), "byte_identical": data == transformed,
                        "redactions": {key: count for key, count in counts.items() if count}})
    result["public-export.json"] = json_text({
        "version": PUBLIC_VERSION, "kind": "sanitized_text_derivative", "files": entries, "omitted": omitted,
        "source_evidence_unchanged": True, "original_receipts_apply_to_original_hashes_only": True,
        "screening": [category for category, _ in _REDACTIONS] + ["private_ip", "private_json_fields", "private_filenames"],
        "limitations": [
            "This is a derivative, not the immutable evidence archive. Redactions and omissions can reduce reproducibility.",
            "Original PDFs and binaries are omitted; inspect the sanitized Markdown instead.",
            "Modified Lean sources do not inherit original kernel receipts. Compare original_sha256 and export_sha256.",
            "Automated screening covers the listed patterns, not every possible private fact. Review the derivative before publishing.",
        ],
    }).encode()
    result["PUBLIC_README.md"] = (
        "# Sanitized public text package / 脱敏公开文本包\n\n"
        "Start with [中文入口](handoff/START_HERE.zh.md) or [English entry](handoff/START_HERE.en.md).\n\n"
        "`public-export.json` maps original hashes to exported hashes and lists redactions and omissions. "
        "Original PDFs are omitted; the bilingual Markdown remains. The original evidence is unchanged. "
        "Altered Lean sources cannot inherit original check receipts. Review this derivative before publishing.\n\n"
        "公开包保留中英文 Markdown；原始 PDF 不复制。请查看转换清单，核对删改及遗漏。"
        "原始证据未修改，脱敏后的 Lean 源码不能直接继承原来的验证回执。\n"
    ).encode()
    result["handoff/files.json"] = file_manifest(result)
    return result
