"""Run one isolated Python candidate and preserve measured evidence."""

import argparse
import importlib
import importlib.metadata
import os
import platform
import resource
import tempfile
import time
from pathlib import Path

from .common import fingerprint, save_json, validate
from .fixtures import cases


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--engine", choices=["backtrader", "vectorbt"], required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--cold-jit", action="store_true")
    args = parser.parse_args()
    cache = tempfile.TemporaryDirectory(prefix="dsc-vectorbt-jit-") if args.cold_jit else None
    if cache is not None:
        os.environ["NUMBA_CACHE_DIR"] = cache.name
    inputs = cases()
    save_json(args.output / "inputs.json", inputs)
    import_start = time.perf_counter()
    probe = importlib.import_module(f".{args.engine}_probe", __package__)
    importlib.import_module(args.engine)
    import_seconds = time.perf_counter() - import_start
    results = {}
    for name, case in inputs.items():
        start = time.perf_counter()
        observed = probe.run(case)
        first_seconds = time.perf_counter() - start
        start = time.perf_counter()
        repeated = probe.run(case)
        warm_seconds = time.perf_counter() - start
        errors = validate(case, observed)
        results[name] = dict(
            input_sha256=fingerprint(case),
            result_sha256=fingerprint(observed),
            repeat_identical=fingerprint(observed) == fingerprint(repeated),
            oracle_passed=not errors,
            oracle_errors=errors,
            first_seconds=first_seconds,
            warm_seconds=warm_seconds,
            observed=observed,
        )
        save_json(args.output / f"{name}.json", results[name])
        print(
            f"{args.engine} {name}: oracle={'PASS' if not errors else 'FAIL'} "
            f"repeat={results[name]['repeat_identical']} equity={observed['valuations'][-1]['equity']}",
            flush=True,
        )
    import pandas as pd

    pd.DataFrame(inputs["rebalance"]["bars"]).to_csv(args.output / "bars.csv", index=False)
    pd.DataFrame(inputs["rebalance"]["bars"]).to_parquet(args.output / "bars.parquet", index=False)
    # Round-trip both local ingestion formats, not a provider download.
    assert pd.read_csv(args.output / "bars.csv").equals(
        pd.read_parquet(args.output / "bars.parquet")
    )
    licenses = {}
    dist = importlib.metadata.distribution(args.engine)
    for file in dist.files or []:
        if "license" in str(file).lower() and str(file).endswith((".txt", ".md", "LICENSE")):
            content = dist.locate_file(file).read_text()
            licenses[str(file)] = fingerprint(content)
            (args.output / Path(str(file)).name).write_text(content)
    report = dict(
        engine=args.engine,
        version=importlib.metadata.version(args.engine),
        python=platform.python_version(),
        platform=platform.platform(),
        cpu=platform.processor(),
        logical_cpus=os.cpu_count(),
        cold_jit_cache=args.cold_jit,
        versions={p: importlib.metadata.version(p) for p in ["pandas", "numpy", "pyarrow"]},
        import_seconds=import_seconds,
        process_peak_rss_kib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss,
        fixture_sha256=fingerprint(inputs),
        license_hashes=licenses,
        results=results,
        limitations=[
            "Fixed known-close order intents, not a forecast implementation.",
            "Synthetic prices; no historical India data or as-of certification.",
            "Immediate cash settlement in these accounting probes.",
            "Split/dividend probes intentionally expose unhandled native actions.",
            "Partial probe tests remainder behavior, not calibrated market liquidity.",
        ],
    )
    save_json(args.output / "summary.json", report)


if __name__ == "__main__":
    main()
