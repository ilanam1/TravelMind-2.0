"""Standalone entry point. Only full-build can initialize an unbounded XML run."""
import argparse
import ctypes
import json
from pathlib import Path
import shutil
from time import perf_counter

from evaluation.corpus_pilot.source import BASE, OUT, digest, save_json
from . import pipeline


def windows_memory():
    data=(ctypes.c_ulonglong*8)()
    # MEMORYSTATUSEX has two DWORDs followed by seven DWORDLONGs.
    ctypes.cast(data,ctypes.POINTER(ctypes.c_ulong))[0]=ctypes.sizeof(data)
    if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(data)):
        raise OSError("Cannot query available Windows physical memory")
    return data[2]


def peak_bytes():
    import sys
    if sys.platform=="win32":
        data=(ctypes.c_size_t*10)()
        data[0]=ctypes.sizeof(data)
        kernel=ctypes.windll.kernel32
        kernel.GetCurrentProcess.restype=ctypes.c_void_p
        if not ctypes.windll.psapi.GetProcessMemoryInfo(ctypes.c_void_p(kernel.GetCurrentProcess()),
                                                       ctypes.byref(data),ctypes.sizeof(data)):
            raise OSError("Cannot measure peak working set")
        return data[1]
    import resource
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss*(1 if sys.platform=="darwin" else 1024)


def preflight(run,config):
    if config["kind"]!="full_xml":
        return
    ancestor=next(p for p in [run,*run.parents] if p.exists())
    gib=1024**3
    if shutil.disk_usage(ancestor).free<config["min_free_gib"]*gib:
        raise ValueError("Free disk space is below the explicit full-run floor")
    import sys
    if sys.platform!="win32":
        raise ValueError("Full-run memory preflight currently supports Windows")
    if windows_memory()<config["min_available_memory_gib"]*gib:
        raise ValueError("Available physical memory is below the explicit full-run floor")


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode",choices=["dry-run","measure","full-build","resume","validate"])
    parser.add_argument("--run-dir",type=Path,required=True)
    parser.add_argument("--xml",type=Path)
    parser.add_argument("--sha256")
    parser.add_argument("--limit",type=int)
    parser.add_argument("--partitions",type=int,default=16)
    parser.add_argument("--min-free-gib",type=float)
    parser.add_argument("--min-available-memory-gib",type=float)
    args=parser.parse_args()
    run=args.run_dir.resolve()
    start=perf_counter()
    if run==BASE or BASE in run.parents:
        parser.error("Choose a run directory outside the accepted pilot tree")
    if args.mode in {"resume","validate"}:
        config=pipeline.read_json(run/"run.json")
    else:
        if not 1<=args.partitions<=256:
            parser.error("Partition count must be 1–256")
        if args.mode=="full-build":
            if args.xml is None or args.sha256 is None or args.limit is not None:
                parser.error("Full build requires explicit XML and SHA-256 and accepts no limit")
            if not (args.min_free_gib and args.min_free_gib>0 and args.min_available_memory_gib
                    and args.min_available_memory_gib>0):
                parser.error("Set positive disk and available-memory preflight floors")
            kind="full_xml"
        else:
            if args.xml is not None and (args.sha256 is None or not 1<=(args.limit or 0)<=150):
                parser.error("Bounded XML requires a digest and a limit of 1–150 pages")
            if args.xml is None and (args.limit is not None or args.sha256 is not None):
                parser.error("Cached pilot reads its pinned sample without extra input flags")
            kind="bounded_xml" if args.xml else "cached_pilot"
        source=args.xml.resolve() if args.xml else OUT/"pages.parquet"
        config=dict(kind=kind,source=str(source),source_sha256=args.sha256 if args.xml else
                    pipeline.read_json(OUT/"sample.json")["cache_sha256"],
                    snapshot=args.sha256 if args.xml else next(v for k,v in pipeline.read_json(OUT/"sample.json")["inputs"].items()
                                                            if k.endswith(".xml.bz2")),
                    partitions=args.partitions,limit=args.limit,inputs=pipeline.fingerprints(),
                    min_free_gib=args.min_free_gib,min_available_memory_gib=args.min_available_memory_gib)
        if kind=="cached_pilot":
            config["sample_sha256"]=digest(OUT/"sample.json")
    preflight(run,config)
    if config["inputs"]!=pipeline.fingerprints() or digest(Path(config["source"]))!=config["source_sha256"]:
        raise ValueError("Source snapshot or pipeline inputs differ from run fingerprints")
    if config["kind"]=="cached_pilot" and digest(OUT/"sample.json")!=config["sample_sha256"]:
        raise ValueError("Cached pilot sample differs")
    if args.mode=="validate":
        outcome=pipeline.validate_global(run,config)
    else:
        outcome=pipeline.execute(run,config)
    if args.mode=="measure":
        size=sum(p.stat().st_size for p in run.rglob("*") if p.is_file() and p.name!="resources.json")
        save_json(run/"resources.json",dict(scope=config["kind"],wall_seconds=round(perf_counter()-start,3),
                                             peak_process_working_set_bytes=peak_bytes(),output_bytes=size))
    print(json.dumps(outcome,ensure_ascii=False))


if __name__=="__main__":
    main()

