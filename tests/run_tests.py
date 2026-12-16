import inspect, sys, traceback, runpy
mod = runpy.run_path(str(__import__("pathlib").Path(__file__).with_name("test_ledger.py")), run_name="test_ledger")
fails = 0
for name, fn in mod.items():
    if name.startswith("test_") and inspect.isfunction(fn):
        try:
            fn(); print("PASS", name)
        except Exception:
            fails += 1; print("FAIL", name); traceback.print_exc()
sys.exit(1 if fails else 0)
