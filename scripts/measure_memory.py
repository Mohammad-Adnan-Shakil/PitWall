"""Measure how much memory the embedding model really uses.

Usage:  python scripts/measure_memory.py
Writes: reports/memory_v1.json
Exit:   0 = all measured, 1 = something could not be measured

Each case runs in its own new process, several times, and the median is kept.
"MB" is resident memory (RSS): what the process holds in RAM, which is what a
hosting limit counts. It is not the size of the model file.

  fastembed  the model as the API loads it (ONNX)
  torch      the same model through PyTorch and transformers, for comparison
  api        the whole API process, with the model loaded
"""
import json
import platform
import statistics
import subprocess
import sys
from datetime import datetime, timezone
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MODEL = "BAAI/bge-small-en-v1.5"
TEXT = "Who won the 2024 Monaco Grand Prix?"
RUNS = 3
CASES = ("fastembed", "torch", "api")
PACKAGES = ("fastembed", "onnxruntime", "torch", "transformers", "psutil")


def load_fastembed():
    from fastembed import TextEmbedding
    model = TextEmbedding(MODEL)
    return model, len(next(iter(model.embed([TEXT]))))


def load_torch():
    import torch
    from transformers import AutoModel, AutoTokenizer
    tokenizer, model = AutoTokenizer.from_pretrained(MODEL), AutoModel.from_pretrained(MODEL)
    with torch.no_grad():
        output = model(**tokenizer(TEXT, return_tensors="pt")).last_hidden_state[:, 0]
    return model, output.shape[1]


def load_api():
    sys.path.insert(0, str(ROOT))
    import main
    from retrieval import embed_text
    return main.app, len(embed_text(TEXT))


def child(case):
    """Runs in the new process: measure, load, embed once, measure again."""
    import psutil
    process = psutil.Process()
    before = process.memory_info().rss
    keep, dimensions = {"fastembed": load_fastembed, "torch": load_torch,
                        "api": load_api}[case]()
    after = process.memory_info()
    # Windows reports the peak; on Linux and macOS it comes from getrusage.
    peak = getattr(after, "peak_wset", None)
    if peak is None:
        import resource
        peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        peak *= 1 if sys.platform == "darwin" else 1024
    assert keep is not None
    print("RESULT " + json.dumps({"empty_process": before, "after_embedding": after.rss,
                                  "peak": peak, "dimensions": dimensions}))


def measure(case):
    samples = []
    for run in range(RUNS + 1):  # the first run may download the model: not counted
        done = subprocess.run([sys.executable, __file__, "--child", case],
                              capture_output=True, text=True, cwd=ROOT)
        line = next((x for x in done.stdout.splitlines() if x.startswith("RESULT ")), None)
        if done.returncode or line is None:
            error = (done.stderr.strip().splitlines() or ["no output"])[-1]
            return {"error": error[:300]}
        if run:
            samples.append(json.loads(line[7:]))

    def mb(key):
        return round(statistics.median(s[key] for s in samples) / 1024**2, 1)

    return {"empty_process_mb": mb("empty_process"),
            "after_embedding_mb": mb("after_embedding"),
            "added_mb": round(mb("after_embedding") - mb("empty_process"), 1),
            "peak_mb": mb("peak"), "dimensions": samples[0]["dimensions"], "runs": RUNS}


def installed(package):
    try:
        return version(package)
    except PackageNotFoundError:
        return None


def main():
    results = {}
    for case in CASES:
        print(f"measuring {case}...", file=sys.stderr, flush=True)
        results[case] = measure(case)
    report = {
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "script": "scripts/measure_memory.py", "model": MODEL,
        "platform": f"{platform.system()} {platform.machine()}, Python {platform.python_version()}",
        "packages": {p: installed(p) for p in PACKAGES}, "results": results,
    }
    out = ROOT / "reports" / "memory_v1.json"
    out.parent.mkdir(exist_ok=True)
    out.write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(json.dumps(report, indent=2))
    print(f"Saved to {out.relative_to(ROOT)}")
    return 1 if any("error" in r for r in results.values()) else 0


if __name__ == "__main__":
    if sys.argv[1:2] == ["--child"]:
        child(sys.argv[2])
    else:
        sys.exit(main())
