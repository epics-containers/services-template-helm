# Template for services repositories

A template for creating new repos for describing services and IOCs within a given beamline or accelerator grouping.

## To create a new services repository

Activate a Python virtual environment, then:

```bash
pip install copier
# this will create a new folder MY_REPO_NAME:
copier copy https://github.com/epics-containers/services-template-helm MY_REPO_NAME
```
You will be asked for a few details and the resulting project is ready to push.
Make the first commit and push the repository.

```bash
cd MY_REPO_NAME
git init -b main
git add .
git commit -m "initial commit"
git remote add origin >>>>paste your repo ssh address here<<<<
git push -u origin main
```

## To update an existing services repo

Again you will need a virtual environment with `copier` installed.
cd into the project you wish to update and execute the following:

```bash
copier update .
```

The first `copier update` to the release that moved the generated repo's root
files into `.services/`, `.github/` and `.gitlab/` needs `copier update --trust`:
a migration in `copier.yml` carries the repo's own edits to the moved files
across.

## Testing the template

`tests/test_template.sh tests/answers/<name>.yml` renders the template from
this checkout with one answers file from `tests/answers/`, then runs the
generated repo's own `.services/ci_verify.py` (pre-commit plus helm
lint/template of each service). It needs `uv`, and docker or podman for the
helm step. The `Test template` GitHub workflow runs it for every answers file.

`uvx --with pyyaml --with pathspec pytest tests` runs the unit
tests of the generated repo's Python scripts.

# To tag a new version of the services repo
```
git tag 2024.8.1
git push origin 2024.8.1
```
