import functools
secrets = {"books": {"business_path": "/tmp/fixture.gnucash", "personal_path": "/tmp/fixture.gnucash"},
           "site": {"name": "Test Farm"}, "valuation": {"shares": 500},
           "discounts": {"Assets": 80, "Liabilities": 100, "Cash": 70, "Grain": 70}}
session_state = {}
def cache_resource(f=None, **k):
    return functools.lru_cache(maxsize=None)(f) if f else (lambda g: functools.lru_cache(maxsize=None)(g))
def cache_data(*a, **k):
    return (lambda f: f) if k or not a else a[0]
