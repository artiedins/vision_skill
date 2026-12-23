#!/usr/bin/env python3
import os
import shlex
import tempfile
from dataclasses import dataclass
from pathlib import Path

SKILL_ROOT = Path(__file__).resolve().parents[2]
SCRATCH_ROOT = Path("/tmp/pq_scratch")


@dataclass
class Model:
    slug: str
    label: str
    endpoint: str
    tier: str
    note: str
    default_look: bool = False


# Every model is pinned to one OpenRouter endpoint tag. The request sets provider.only to that
# tag with allow_fallbacks false, so a call either reaches this endpoint or fails loudly.
# A tag without a region segment also matches that provider's regional siblings (for example
# amazon-bedrock includes amazon-bedrock/us-east-1). Pass the region form to narrow it further.
# Google Gemini 4 flex models use google-ai-studio/flex where listed; Argon only has
# google-vertex/global (and priority) on OpenRouter, so it is pinned there.
ALLOWED = [
    Model(
        "openai/gpt-6.1-terra",
        "GPT-6.1 Terra",
        "openai/flex",
        "cheap",
        "Default for look and general checks at low effort: fast UI, screenshot, document, and coordinate reading.",
        default_look=True,
    ),
    Model(
        "meta/muse-ember-1.1",
        "Muse Ember 1.1",
        "google-vertex/global",
        "cheap",
        "Ultra-cheap multimodal reader for bulk passes, triage, and figure checks; high throughput on Vertex.",
    ),
    Model(
        "google/gemini-4-hydrogen",
        "Gemini 4 Hydrogen",
        "google-ai-studio/flex",
        "mid",
        "Fast Gemini 4 reading of charts, tables, and structured scenes on Google AI Studio flex.",
    ),
    Model(
        "google/gemini-helium",
        "Gemini Helium",
        "google-ai-studio/flex",
        "mid",
        "Mid-tier Gemini on Google AI Studio flex; same list price as Hydrogen.",
    ),
    Model(
        "google/gemini-4-neon",
        "Gemini 4 Neon",
        "google-ai-studio/flex",
        "mid",
        "Stronger Gemini 4 reader on Google AI Studio flex for dense layouts and subtle visual details.",
    ),
    Model(
        "google/gemini-4-carbon",
        "Gemini 4 Carbon",
        "google-ai-studio/flex",
        "premium",
        "High-capability Gemini 4 on Google AI Studio flex for difficult scenes, geometry, and comparisons.",
    ),
    Model(
        "google/gemini-4-argon",
        "Gemini 4 Argon",
        "google-vertex/global",
        "premium",
        "Top Gemini 4 reader; no flex pin is listed on OpenRouter, so pinned to google-vertex/global.",
    ),
    Model(
        "openai/gpt-6.2-sol",
        "GPT-6.2 Sol",
        "amazon-bedrock/global",
        "mid",
        "Recent OpenAI mid-tier reader on Amazon Bedrock; use --json rather than --schema on this pin.",
    ),
    Model(
        "openai/gpt-6.3-astra",
        "GPT-6.3 Astra",
        "amazon-bedrock/global",
        "premium",
        "Flagship OpenAI reader on Amazon Bedrock for hard reasoning, tie-breaks, and cross-family verification.",
    ),
]
BY_SLUG = {m.slug: m for m in ALLOWED}
SHORT = {m.slug.split("/")[1]: m.slug for m in ALLOWED}

# Per-(model, endpoint) upload caps, keyed by (slug, endpoint tag). Empty by default: no universal
# request-size limit is assumed, and images.upload_bytes only enforces a cap that is listed here.
UPLOAD_LIMITS = {}


def resolve_model(name):
    return SHORT.get(name, name)


def is_allowed(name):
    return resolve_model(name) in BY_SLUG


def model_of(name):
    return BY_SLUG.get(resolve_model(name))


def default_model():
    chosen = next((m.slug for m in ALLOWED if m.default_look), None)
    return chosen or (ALLOWED[0].slug if ALLOWED else "")


def default_state_dir():
    # Keep catalog caches (~1.7 MB), spend ledgers, and multi-turn scratch threads outside project
    # workspaces by default so `look` and `vision.py` never litter workspaces with `vision_runs/`
    # directories. Durable visual findings belong in the project's normal notes and reports.
    try:
        SCRATCH_ROOT.mkdir(parents=True, exist_ok=True)
        return SCRATCH_ROOT / "vision"
    except OSError:
        return Path(tempfile.gettempdir()) / f"vision_skill_{os.getuid()}"


def read_env_file(path):
    values = {}
    for number, line in enumerate(Path(path).read_text(encoding="utf-8").splitlines(), 1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:]
        if "=" not in line:
            raise ValueError(f"invalid .env assignment at line {number}")
        key, value = line.split("=", 1)
        # Parse quotes and comments, never execute or expand shell expressions.
        tokens = shlex.split(value, comments=True)
        if len(tokens) > 1:
            raise ValueError(f"quote values containing spaces in .env line {number}")
        values[key.strip()] = tokens[0] if tokens else ""
    return values


def _env_candidates():
    # Priority order: cwd/.env, <project>/.env when installed under <project>/skills/vision_skill,
    # /workspace/.env (the sandbox mount point inside run_agent.sh), then SKILL_ROOT/.env.
    raw = [Path.cwd() / ".env"]
    if SKILL_ROOT.parent.name == "skills":
        raw.append(SKILL_ROOT.parents[1] / ".env")
    raw.extend([Path("/workspace/.env"), SKILL_ROOT / ".env"])
    seen = set()
    ordered = []
    for path in raw:
        key = str(path.resolve()) if path.exists() else str(path)
        if key not in seen:
            seen.add(key)
            ordered.append(path)
    return ordered


def find_env_file(explicit=None):
    if explicit is not None:
        path = Path(explicit).expanduser().resolve()
        if not path.is_file():
            raise ValueError(f"explicit .env file does not exist: {path}")
        return path
    existing = [p for p in _env_candidates() if p.is_file()]
    if not existing:
        return None
    # Prefer the first existing .env that actually defines OR_API_KEY so an unrelated project .env
    # without OpenRouter credentials does not shadow skills/vision_skill/.env.
    for path in existing:
        try:
            if read_env_file(path).get("OR_API_KEY"):
                return path
        except (ValueError, OSError):
            continue
    return existing[0]


@dataclass
class Config:
    api_key: str = ""
    mgmt_key: str = ""
    env_file: Path = None
    state_dir: Path = None
    timeout: int = 300

    def runs_dir(self):
        return self.state_dir / "runs"

    def threads_dir(self):
        return self.state_dir / "threads"

    def prepared_dir(self):
        return self.state_dir / "prepared"


def load_config(env_file=None, state_dir=None, timeout=None):
    if env_file is not None:
        file = find_env_file(env_file)
        values = read_env_file(file)
    else:
        file = find_env_file(None)
        values = {}
        # Merge candidate .env files in reverse priority so higher-priority files win on conflicts
        # while a fallback .env can still supply OR_API_KEY or OR_MGMNT_KEY.
        for candidate in reversed([p for p in _env_candidates() if p.is_file()]):
            parsed = read_env_file(candidate)
            for k, v in parsed.items():
                if v:
                    values[k] = v

    # .env first, then a variable of the same name in the process environment.
    def setting(name):
        return values.get(name) or os.environ.get(name) or ""

    seconds = 300 if timeout is None else timeout
    if seconds <= 0:
        raise ValueError("timeout must be positive")
    state = state_dir or os.environ.get("VISION_STATE_DIR") or default_state_dir()
    return Config(
        api_key=setting("OR_API_KEY"),
        mgmt_key=setting("OR_MGMNT_KEY"),
        env_file=file,
        state_dir=Path(state).expanduser().resolve(),
        timeout=seconds,
    )
