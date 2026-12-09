"""Run the agy CLI (Gemini, with web search) non-interactively and extract JSON from its output.

All LLM reasoning in this project goes through here. Raw outputs are saved to engine/logs/.
"""
import json, os, re, subprocess, sys, tempfile, time
from datetime import datetime
from pathlib import Path

ENGINE = Path(__file__).resolve().parent
LOGS = ENGINE / "logs"
AGY = os.environ.get("AGY_BIN", r"C:\Users\David\AppData\Local\agy\bin\agy.exe")
MODEL = os.environ.get("AGY_MODEL", "gemini-4-neon-medium")   # stock-pick reasoning (recommend, learn); Neon since 2026-12-06 at DP's request
PRINT_TIMEOUT = 1200
PROC_TIMEOUT = 1300
MAX_ARG_CHARS = 24000   # CreateProcess limit is ~32k chars; longer prompts go through a file


def extract_json(text, require_keys=None):
    """Strip fences, then return the first parseable JSON object (optionally containing any of require_keys)."""
    text = re.sub(r"```(?:json|JSON)?", "", text or "")
    decoder = json.JSONDecoder()
    start = text.find("{")
    best = None
    while start != -1:
        try:
            obj, end = decoder.raw_decode(text[start:])
            if isinstance(obj, dict):
                if not require_keys or any(k in obj for k in require_keys):
                    return obj
                best = best or obj
            start = text.find("{", start + max(end, 1))
            continue
        except json.JSONDecodeError:
            pass
        start = text.find("{", start + 1)
    return None if require_keys else best


def _run_once(prompt, tag, attempt):
    LOGS.mkdir(parents=True, exist_ok=True)
    tmpdir = os.environ.get("TEMP") or tempfile.gettempdir()
    send = prompt
    pfile = None
    if len(prompt) > MAX_ARG_CHARS:
        pfile = Path(tmpdir) / f"agy_prompt_{tag}_{os.getpid()}.txt"
        pfile.write_text(prompt, encoding="utf-8")
        send = (f"Read the file {pfile} in full (it contains your complete task instructions and data) "
                f"and carry out the task exactly as specified there. Output only what that file asks for.")
    cmd = [AGY, "-p", send, "--model", MODEL, "--print-timeout", f"{PRINT_TIMEOUT}s"]
    if pfile:
        cmd += ["--add-dir", tmpdir]
    t0 = time.time()
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace",
                           timeout=PROC_TIMEOUT, cwd=tmpdir)
        out = (p.stdout or "") + ("\n[stderr]\n" + p.stderr if p.stderr else "")
        rc = p.returncode
    except subprocess.TimeoutExpired as e:
        out = "[timeout]\n" + ((e.stdout or b"").decode("utf-8", "replace") if isinstance(e.stdout, bytes) else (e.stdout or ""))
        rc = -1
    finally:
        if pfile and pfile.exists():
            try:
                pfile.unlink()
            except OSError:
                pass
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    raw_path = LOGS / f"agy_{tag}_{stamp}_try{attempt}.txt"
    raw_path.write_text(f"# rc={rc} seconds={time.time() - t0:.0f} prompt_chars={len(prompt)}\n# PROMPT:\n{prompt}\n\n# OUTPUT:\n{out}",
                        encoding="utf-8")
    return out, rc, raw_path


def ask_json(prompt, tag="call", require_keys=None, retries=1):
    """Returns (obj_or_None, info dict). Retries once on failure to produce parseable JSON."""
    info = {"tag": tag, "attempts": 0, "raw_files": [], "ok": False}
    for attempt in range(retries + 1):
        info["attempts"] += 1
        out, rc, raw = _run_once(prompt, tag, attempt)
        info["raw_files"].append(str(raw))
        obj = extract_json(out, require_keys)
        if obj is not None:
            info["ok"] = True
            return obj, info
        print(f"[agy:{tag}] attempt {attempt} produced no parseable JSON (rc={rc}); see {raw}", flush=True)
    return None, info


if __name__ == "__main__":
    o, i = ask_json('Return only this JSON: {"ok": true, "n": 2}', tag="selftest")
    print(o, i)
