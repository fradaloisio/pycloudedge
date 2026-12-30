# pycloudedge 0.7.0 release preparation

The release notes are in the `0.7.0` section of `CHANGELOG.md`.
Python 3.10 and newer are supported. CI tests Python 3.10 and 3.14.
CloudEdge Home Assistant 1.10.1 pins pycloudedge 0.6.1. Publishing this
library does not change the integration's dependency.

## Build a candidate without releasing

Use an isolated environment with `requirements-dev.txt` installed. From this
repository root:

```sh
python -m pip install -r requirements-dev.txt
python -m pytest tests/ -p no:cacheprovider -o addopts='' -q
SETUPTOOLS_SCM_PRETEND_VERSION_FOR_PYCLOUDEDGE=0.7.0 python -m build --outdir dist-staging/0.7.0
python -m twine check --strict dist-staging/0.7.0/*
git diff --check
```

The version override produces a local **0.7.0** candidate without a Git tag;
it does not publish anything. `cloudedge/_version.py` is generated and ignored,
so there is no tracked version constant to bump.

Install the wheel in fresh Python **3.10** and **3.14** environments with
`pytest` and the runtime dependencies, including the optional `paho-mqtt`.
Copy `tests/` outside this checkout and run the suite from there so imports
exercise the installed wheel. Check both `cloudedge.__version__` and
`importlib.metadata.version('pycloudedge')` report **0.7.0**. Also build a wheel
from the source archive and run the same checks. This catches missing source
files and package metadata differences.

Test compatibility with the integration in a separate Python 3.14 environment.
Install its development requirements first, then install the candidate wheel
with `--no-deps --force-reinstall`. Confirm that Python imports the candidate
and run the integration suite. Keep the published integration pin unchanged.

## Publication after approval

1. Review and commit the candidate with the owner's configured author identity,
   without `Co-authored-by` trailers; merge it and require CI to pass.
2. Create and push **v0.7.0** on the approved commit.
3. In a fresh checkout of that tag, with no version override, run `python -m build`
   into an empty output directory and `python -m twine check --strict dist/*`.
   Confirm the wheel and source archive metadata both say **0.7.0**, and rerun
   installed-artifact tests.
4. Upload only those checked **0.7.0** files to PyPI and publish the GitHub
   release using the changelog section as its notes.
5. Install **pycloudedge==0.7.0** from PyPI in a fresh environment and verify
   the version and imports. Compare PyPI file hashes with the release files.

Prepared local archives are candidates, not published releases. Keep account
files, logs, caches and credentials out of every archive.
