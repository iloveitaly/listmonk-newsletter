# zsh is the default shell under macos, let's mirror it everywhere
set shell := ["zsh", "-ceuB", "-o", "pipefail", "-o", "extended_glob"]

# determines what shell to use for [script]
set script-interpreter := ["zsh", "-euB", "-o", "pipefail", "-o", "extended_glob"]

# prevent gh commands from hanging on an interactive pager
export GH_PAGER := "cat"

# set up the python environment. mise creates and activates .venv when the shell is activated.
setup:
    [ -f mise.local.toml ] || cp mise.local.example.toml mise.local.toml
    uv venv --allow-existing && uv sync
    # installs a .pth file into the virtualenv for colored tracebacks
    uv run beautiful-traceback
    # keep IDE-specific rule files and ignore entries in sync with instructions.md
    if [ -f instructions.md ]; then uvx llm-ide-rules explode && uvx llm-ide-rules ignores; fi
    @echo "activate: source ./.venv/bin/activate"

# install this checkout globally in editable mode, including existing mise environments
[script]
install_editable:
    command -v jq >/dev/null
    METADATA=$(uv run --no-project --python '>=3.13' python -c 'import json, tomllib; from pathlib import Path; p = tomllib.loads(Path("pyproject.toml").read_text())["project"]; print(json.dumps({"name": p["name"], "scripts": list(p.get("scripts", {}))}))')
    PACKAGE=$(echo "$METADATA" | jq -r '.name')
    # python distribution names are normalized for uv/pipx environment directories
    ENV_NAME=$(echo "$PACKAGE" | tr '[:upper:]' '[:lower:]' | sed -E 's/[-_.]+/-/g')

    uv tool install --force --editable .

    if ! command -v mise >/dev/null; then
        echo "mise not on PATH; uv tool only"
    else
        INSTALLS=$(mise ls --json --installed "pipx:$PACKAGE")
        echo "$INSTALLS" | jq -r '.[].install_path' | while IFS= read -r INSTALL_PATH; do
            [ -n "$INSTALL_PATH" ] || continue
            PY=""
            for CANDIDATE in "$INSTALL_PATH/$ENV_NAME/bin/python" "$INSTALL_PATH/.mise-uv/.venv/bin/python"; do
                if [ -x "$CANDIDATE" ]; then
                    PY="$CANDIDATE"
                    break
                fi
            done
            if [ -z "$PY" ]; then
                echo "skip $INSTALL_PATH (no venv python)"
                continue
            fi
            echo "editable into mise env: $INSTALL_PATH"
            uv pip install --python "$PY" --reinstall-package "$PACKAGE" --editable .
        done
    fi

    echo "$METADATA" | jq -r '.scripts[]' | while IFS= read -r CLI; do
        command -v "$CLI"
    done

# upgrade mise tools and python dependencies, optionally bumping pyproject.toml constraints
[script]
[arg("bump_constraints", long="bump-constraints", value="true", help="Bump pyproject.toml minimum constraints using uv-bump")]
upgrade bump_constraints="false":
    # A system-managed mise binary (for example /usr/local/bin/mise) cannot replace itself.
    # Keep going so tool and dependency upgrades still run.
    mise self-update --yes || echo "mise self-update skipped"
    # upgrade keeps the backend recorded in mise.lock; switch first so the bump uses the registry's current backend
    mise backends switch --yes
    mise upgrade --yes --local
    # Upgrade rewrites the current platform. Lock refreshes the other lockfile_platforms entries.
    mise lock
    uv sync --all-groups --all-extras -U

    # Re-explode local instructions.md. Do not re-download; download's default repo
    # is not the python-package-prompts repo this template copies from, and a
    # download would replace project-specific edits.
    if [ -f instructions.md ]; then uvx llm-ide-rules explode && uvx llm-ide-rules ignores; fi

    if [ "{{bump_constraints}}" = "true" ]; then
        uvx uv-bump -v
    fi

test:
    uv run pytest -v

[script]
lint FILES=".":
    set +e
    EXIT_CODE=0

    if [ -n "${CI:-}" ]; then
        uv run ruff check --output-format=github {{FILES}} || EXIT_CODE=$?
        uv run ruff format --check {{FILES}} || EXIT_CODE=$?

        uv run ty check --output-format=github {{FILES}} || EXIT_CODE=$?
    else
        uv run ruff check {{FILES}} || EXIT_CODE=$?
        uv run ruff format --check {{FILES}} || EXIT_CODE=$?
        uv run ty check {{FILES}} || EXIT_CODE=$?
    fi

    # scan git history for secrets; run `just gitleaks_baseline` to update .gitleaksignore
    gitleaks git --no-banner --redact=20 || EXIT_CODE=$?

    if [ $EXIT_CODE -ne 0 ]; then
        echo "One or more linting checks failed"
        exit 1
    fi

# write current gitleaks findings to .gitleaksignore
[script]
gitleaks_baseline:
    TMP_PATH=$(mktemp)
    # gitleaks exits 1 when it finds secrets, which is expected while baselining
    gitleaks git --no-banner --redact=20 --report-format json --report-path="$TMP_PATH" || true
    jq -r '(. // [])[] | .Fingerprint' "$TMP_PATH" | sort > .gitleaksignore
    rm -f "$TMP_PATH"
    echo "Wrote $(wc -l < .gitleaksignore | tr -d ' ') fingerprints to .gitleaksignore"

lint-fix:
    uv run ruff check . --fix
    uv run ruff format .

clean:
    rm -rf *.egg-info .venv tmp || true
    rm -f data/state.json || true
    find . -type f -name "*.pyc" -delete
    find . -type d -name "__pycache__" -delete || true

# update copier template
update_from_upstream_template:
    uv tool run --with jinja2_shell_extension \
        copier@latest update --vcs-ref=HEAD --trust --skip-tasks --skip-answered

backup-db:
    mkdir -p tmp
    cp -R data/ tmp/data/

restore-db:
    rm -f data/state.json || true
    cp -f tmp/data/state.json data/ 2>/dev/null || true

pull-db:
    docker --context orangepi cp orange-listmonk-newsletter-1:/app/data/state.json data/

push-db:
    docker --context orangepi cp data/state.json orange-listmonk-newsletter-1:/app/data/state.json

# one-time manual migration: convert legacy data/*.txt state files into state.json
[script]
migrate-legacy-state DATA_DIR="data":
    uv run python -c '
    import sys
    from pathlib import Path
    from listmonk_newsletter.state import NewsletterState, save_state

    data_dir = Path(sys.argv[1])

    def read_opt(name: str) -> str | None:
        path = data_dir / name
        if not path.exists():
            return None
        text = path.read_text(encoding="utf-8").strip()
        return text or None

    links_text = read_opt("processed_links.txt")
    links = [line.strip() for line in links_text.splitlines() if line.strip()] if links_text else []
    state = NewsletterState(
        processed_links=links,
        last_github_checked=read_opt("last_github_checked.txt"),
        last_readwise_checked=read_opt("last_readwise_checked.txt"),
    )
    target = data_dir / "state.json"
    save_state(state, target)
    print(f"Wrote {target} ({len(links)} links)")
    ' "{{DATA_DIR}}"

# output logs of the last failed 'build' workflow for the current branch
[script]
github_last_build_failure:
    BRANCH=$(git branch --show-current)

    # fetch last 20 runs to skip metadata sync and dependabot workflows
    JSON=$(gh run list -b "$BRANCH" -L 20 --json databaseId,conclusion,workflowName)
    TARGET=$(echo "$JSON" | jq 'map(select(.workflowName | test("build"; "i"))) | .[0]')

    if [[ "$TARGET" == "null" ]]; then
        echo "No 'build' workflows found in the last 20 runs for $BRANCH."
        exit 0
    fi

    CONCLUSION=$(echo "$TARGET" | jq -r .conclusion)
    ID=$(echo "$TARGET" | jq -r .databaseId)

    if [[ "$CONCLUSION" == "success" ]]; then
        echo "latest build succeeded"
    else
        gh run view "$ID" --log-failed
    fi

# rerun only failed jobs for the last failed 'build' workflow for the current branch
[script]
github_rerun_failed:
    BRANCH=$(git branch --show-current)
    JSON=$(gh run list -b "$BRANCH" -s failure -L 20 --json databaseId,workflowName)
    ID=$(echo "$JSON" | jq -r 'map(select(.workflowName | test("build"; "i"))) | .[0].databaseId')

    if [[ "$ID" == "null" ]]; then
        echo "No failed 'build' workflows found for $BRANCH."
        exit 0
    fi

    echo "Rerunning failed jobs for run $ID..."
    gh run rerun "$ID" --failed

github_repo_set_metadata:
    gh repo edit \
        --description "$(yq '.project.description' pyproject.toml)" \
        --homepage "$(yq '.project.urls.Repository' pyproject.toml)" \
        --add-topic "$(yq '.project.keywords | join(",")' pyproject.toml)"
