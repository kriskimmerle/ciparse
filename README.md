# ciparse

**CI/CD Log Error Extractor** — Cut through verbose CI logs to find what actually failed.

CI logs are noisy. Timestamps, ANSI codes, group markers, progress bars, and hundreds of lines of output to wade through for one error. ciparse extracts the actionable errors, categorizes them, and optionally suggests fixes.

## The Problem

```
# This is what CI failure debugging looks like:
gh run view --log-failed | less    # scroll... scroll... scroll...
```

ciparse turns 500 lines of raw CI output into:

```
📦 DEPENDENCY (1)
  ✖ npm ERR! code ERESOLVE
    │ Could not resolve dependency: peer react@"^17.0.0"
    💡 Try: npm install --legacy-peer-deps

🔨 COMPILATION (2)
  ✖ src/Dashboard.tsx:45 - error TS2339: Property 'data' does not exist on type 'Response'
  ✖ src/format.ts:12 - error TS7006: Parameter 'x' implicitly has an 'any' type

🧪 TEST_FAILURE (1)
  ✖ FAIL src/components/__tests__/Dashboard.test.tsx
    │ Expected "Item 1", received ""
```

## Install

```bash
curl -O https://raw.githubusercontent.com/kriskimmerle/ciparse/main/ciparse.py
chmod +x ciparse.py
```

Requires Python 3.9+. No pip install needed.

## Usage

```bash
# Pipe from GitHub CLI (most common)
gh run view --log-failed | python3 ciparse.py

# Parse a log file
python3 ciparse.py build.log

# Show fix suggestions
python3 ciparse.py --suggest build.log

# JSON output (for automation)
python3 ciparse.py --json build.log

# Compact one-line-per-error output
python3 ciparse.py --compact build.log

# Force format detection
python3 ciparse.py --format github build.log

# CI mode (exit 1 if errors found)
python3 ciparse.py --check build.log
```

## Supported Formats

| Format | Detection | Sources |
|--------|-----------|---------|
| **GitHub Actions** | `##[group]`, `##[error]`, `::error::`, timestamps | `gh run view --log`, `gh run view --log-failed` |
| **GitLab CI** | `section_start:`, `$ ` command echo | Job log downloads |
| **Generic** | Fallback | Any build output, make, cargo, npm, pytest |

Format is auto-detected. Use `--format` to override.

## Error Categories (15)

| Category | Emoji | What it catches |
|----------|-------|-----------------|
| COMPILATION | 🔨 | TypeScript, Rust, C/C++, Go, Java build errors |
| TEST_FAILURE | 🧪 | pytest, jest, RSpec, Go test, Rust test failures |
| DEPENDENCY | 📦 | npm/pip/cargo resolution failures, missing modules |
| PERMISSION | 🔒 | EACCES, permission denied, sudo required |
| TIMEOUT | ⏰ | Timed out, deadline exceeded, job cancelled |
| NETWORK | 🌐 | ECONNREFUSED, SSL errors, HTTP 4xx/5xx |
| CONFIGURATION | ⚙️ | Invalid config, missing env vars, parse errors |
| RESOURCE | 💾 | Out of memory, disk full, OOM killed |
| SYNTAX | 📝 | Python SyntaxError, unexpected token |
| RUNTIME | 💥 | Tracebacks, panics, segfaults, exceptions |
| DOCKER | 🐳 | Image not found, pull failures, Dockerfile errors |
| AUTHENTICATION | 🔑 | 401/403, expired tokens, missing secrets |
| NOT_FOUND | 🔍 | Command not found, ENOENT, missing files |
| VERSION | 📌 | Incompatible versions, deprecated features |
| UNKNOWN | ❓ | Unrecognized error patterns |

## Smart Features

- **ANSI stripping** — handles colored CI output
- **Traceback extraction** — Python tracebacks parsed into single errors with file/line
- **Block grouping** — consecutive `npm ERR!` lines become one error, not 12
- **Boilerplate filtering** — removes GHA "Process completed with exit code 1" noise
- **Overlap dedup** — related errors collapsed into most informative one
- **Fix suggestions** — actionable hints for common errors (`--suggest`)
- **File references** — extracted from error messages (`file.ts:45:18`)

## Example: GitHub Actions Pipeline

```bash
# View failed run and parse
gh run view 12345 --log-failed | python3 ciparse.py --suggest

# Or save and parse
gh run view 12345 --log-failed > fail.log
python3 ciparse.py --suggest fail.log
```

## CI Integration

```yaml
# Automatically parse failures and comment on PR
- name: Parse CI failures
  if: failure()
  run: |
    gh run view ${{ github.run_id }} --log-failed | python3 ciparse.py --json > errors.json
    # Post to PR, Slack, etc.
```

## Output Formats

| Flag | Format | Use case |
|------|--------|----------|
| *(default)* | Rich text with colors | Terminal reading |
| `--json` | JSON | Automation, CI integration |
| `--compact` | One line per error | Quick overview, grep |
| `--no-color` | Plain text | Piping, file output |

## License

MIT
