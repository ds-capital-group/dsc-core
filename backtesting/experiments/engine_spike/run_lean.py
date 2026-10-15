"""Run the pinned source-built LEAN launcher without the hosted service or CLI."""

import argparse
import json
import os
import platform
import resource
import shutil
import subprocess
import sys
import time
import zipfile
from pathlib import Path

from .common import fingerprint, save_json, validate
from .fixtures import cases


def write_data(case, folder, lean):
    for part in ["market-hours", "symbol-properties"]:
        shutil.copytree(lean / "Data" / part, folder / part, dirs_exist_ok=True)
    for b in case["bars"]:
        symbol = ("spike" + b["symbol"]).lower()
        day = b["session"].replace("-", "")
        path = folder / "equity" / "usa" / "minute" / symbol / f"{day}_trade.zip"
        path.parent.mkdir(parents=True, exist_ok=True)
        # Native LEAN US equity minute format: milliseconds since midnight, prices * 10000.
        lines = []
        for millis, price in [(34200000, b["open"]), (57540000, b["close"])]:
            lines.append(",".join(map(str, [millis, *([round(price * 10000)] * 4), 500])))
        with zipfile.ZipFile(path, "w") as archive:
            archive.writestr(f"{day}_{symbol}_minute_trade.csv", "\n".join(lines) + "\n")
    # Stable identities and no factor adjustments for baseline / intentionally unhandled probes.
    for symbol in sorted({("spike" + b["symbol"]).lower() for b in case["bars"]}):
        map_file = folder / "equity" / "usa" / "map_files" / f"{symbol}.csv"
        map_file.parent.mkdir(parents=True, exist_ok=True)
        map_file.write_text(f"20000101,{symbol},P\n20501231,{symbol},P\n")
        factor = folder / "equity" / "usa" / "factor_files" / f"{symbol}.csv"
        factor.parent.mkdir(parents=True, exist_ok=True)
        if case["actions"] and symbol == "spikea":
            action = case["actions"][0]
            price_factor = 0.98 if action["kind"] == "dividend" else 1
            split_factor = 0.5 if action["kind"] == "split" else 1
            factor.write_text(
                f"19980102,{price_factor},{split_factor},100\n20240103,{price_factor},{split_factor},100\n20501231,1,1,1\n"
            )
        else:
            factor.write_text("19980102,1,1,1\n20501231,1,1,1\n")


def config(lean, work, case_path, result_path):
    return {
        "environment": "backtesting",
        "algorithm-type-name": "EngineProbe",
        "algorithm-language": "Python",
        "algorithm-location": str(Path(__file__).with_name("lean_algorithm.py").resolve()),
        "data-folder": str(work / "data"),
        "results-destination-folder": str(work / "native"),
        "close-automatically": True,
        "live-mode": False,
        "log-handler": "QuantConnect.Logging.ConsoleLogHandler",
        "messaging-handler": "QuantConnect.Messaging.Messaging",
        "job-queue-handler": "QuantConnect.Queues.JobQueue",
        "api-handler": "QuantConnect.Api.Api",
        "map-file-provider": "QuantConnect.Data.Auxiliary.LocalDiskMapFileProvider",
        "factor-file-provider": "QuantConnect.Data.Auxiliary.LocalDiskFactorFileProvider",
        "data-provider": "QuantConnect.Lean.Engine.DataFeeds.DefaultDataProvider",
        "object-store": "QuantConnect.Lean.Engine.Storage.LocalObjectStore",
        "setup-handler": "QuantConnect.Lean.Engine.Setup.BacktestingSetupHandler",
        "result-handler": "QuantConnect.Lean.Engine.Results.BacktestingResultHandler",
        "data-feed-handler": "QuantConnect.Lean.Engine.DataFeeds.FileSystemDataFeed",
        "real-time-handler": "QuantConnect.Lean.Engine.RealTime.BacktestingRealTimeHandler",
        "history-provider": [
            "QuantConnect.Lean.Engine.HistoricalData.SubscriptionDataReaderHistoryProvider"
        ],
        "transaction-handler": "QuantConnect.Lean.Engine.TransactionHandlers.BacktestingTransactionHandler",
        "job-user-id": "0",
        "api-access-token": "",
        "job-organization-id": "",
        "parameters": {"case-path": str(case_path), "result-path": str(result_path)},
    }


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--lean", type=Path, required=True)
    p.add_argument("--dotnet", type=Path, required=True)
    p.add_argument("--icu", type=Path)
    p.add_argument("--embedded-python", type=Path, default=Path(sys.executable))
    p.add_argument("--output", type=Path, required=True)
    p.add_argument("--case", default=None)
    p.add_argument("--mode", choices=["native", "python"], default="native")
    args = p.parse_args()
    lean, output = args.lean.resolve(), args.output.resolve()
    build = lean / "Launcher" / "bin" / "Release"
    python_info = json.loads(
        subprocess.check_output(
            [
                str(args.embedded_python),
                "-c",
                "import sys,json; print(json.dumps([sys.base_prefix, f'{sys.version_info.major}.{sys.version_info.minor}', sys.prefix]))",
            ],
            text=True,
        )
    )
    python_home, python_version = Path(python_info[0]), python_info[1]
    env = os.environ.copy()
    env.update(
        PYTHONNET_PYDLL=str(python_home / f"lib/libpython{python_version}.so.1.0"),
        PYTHONHOME=str(python_home),
        PYTHONPATH=os.pathsep.join(
            [
                str(build),
                str(Path(__file__).parent.resolve()),
                str(Path(python_info[2]) / f"lib/python{python_version}/site-packages"),
            ]
        ),
        DOTNET_CLI_TELEMETRY_OPTOUT="1",
    )
    if args.icu:
        env["LD_LIBRARY_PATH"] = (
            str(args.icu.resolve()) + os.pathsep + env.get("LD_LIBRARY_PATH", "")
        )
    results = {}
    for name, case in cases().items():
        if args.case and name != args.case:
            continue
        work = output / name
        work.mkdir(parents=True, exist_ok=True)
        save_json(work / "case.json", case)
        write_data(case, work / "data", lean)
        repeated = []
        times = []
        for attempt in range(2):
            observed_path = work / f"observed-{attempt}.json"
            observed_path.unlink(missing_ok=True)
            settings = config(lean, work, work / "case.json", observed_path)
            if args.mode == "native":
                settings["algorithm-language"] = "CSharp"
                settings["algorithm-location"] = str(
                    Path(__file__).parent.resolve()
                    / "lean_bridge/bin/Release/net10.0/DscEngineProbe.dll"
                )
            save_json(work / "config.json", settings)
            start = time.perf_counter()
            with (work / f"launcher-{attempt}.log").open("w") as log:
                completed = subprocess.run(
                    [
                        str(args.dotnet.resolve()),
                        str(build / "QuantConnect.Lean.Launcher.dll"),
                        "--config",
                        str(work / "config.json"),
                    ],
                    cwd=build,
                    env=env,
                    stdout=log,
                    stderr=subprocess.STDOUT,
                    timeout=120,
                    check=False,
                )
            times.append(time.perf_counter() - start)
            if completed.returncode or not observed_path.exists():
                save_json(
                    work / "failure.json",
                    dict(
                        engine="LEAN",
                        mode=args.mode,
                        returncode=completed.returncode,
                        embedded_python=python_info,
                        log_tail=(work / f"launcher-{attempt}.log").read_text().splitlines()[-12:],
                        observed=json.loads(observed_path.read_text())
                        if observed_path.exists()
                        else None,
                    ),
                )
                raise RuntimeError(f"LEAN {name} failed; see {work / f'launcher-{attempt}.log'}")
            repeated.append(json.loads(observed_path.read_text()))
        observed = repeated[0]
        if not observed["valuations"]:
            raise RuntimeError(f"LEAN {name} produced no valuations; inspect local data and log")
        errors = validate(case, observed)
        results[name] = dict(
            input_sha256=fingerprint(case),
            result_sha256=fingerprint(observed),
            repeat_identical=fingerprint(observed) == fingerprint(repeated[1]),
            oracle_passed=not errors,
            oracle_errors=errors,
            first_seconds=times[0],
            warm_seconds=times[1],
            observed=observed,
        )
        save_json(work / "result.json", results[name])
        print(
            f"LEAN {name}: oracle={'PASS' if not errors else 'FAIL'} "
            f"repeat={results[name]['repeat_identical']} equity={observed['valuations'][-1]['equity']}",
            flush=True,
        )
    save_json(
        output / "summary.json",
        dict(
            engine="LEAN",
            commit=subprocess.check_output(
                ["git", "-C", str(lean), "rev-parse", "HEAD"], text=True
            ).strip(),
            python=sys.version,
            mode=args.mode,
            platform=platform.platform(),
            process_peak_rss_kib=resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss,
            engine_dependency_sha256=fingerprint(
                (build / "QuantConnect.Lean.Launcher.deps.json").read_text()
            ),
            bridge_source_sha256=fingerprint(
                Path(__file__).with_name("lean_bridge").joinpath("EngineProbe.cs").read_text()
            ),
            results=results,
            limitations=[
                "Synthetic US-equity subscription format in USD, not Indian data certification.",
                "Only two minute observations per session, not intraday market data.",
                "Immediate settlement for cross-engine cash oracles.",
                "Corporate-action probes use locally generated LEAN factor-file events.",
                "Native bridge uses a supported synthetic daily-cap fill model.",
            ],
        ),
    )


if __name__ == "__main__":
    main()
