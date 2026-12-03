import os
from pathlib import Path
from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")

DB_PATH = BASE_DIR / "cine_taste.db"
NETFLIX_PROFILE = os.environ.get("NETFLIX_PROFILE", "").strip()

DEFAULT_REGION = "IL"
DEFAULT_BATCH_SIZE = 6
DEFAULT_SURPRISE_PCT = 25  # 0 to 100: controls share of wildcard/adjacent picks

# Hard exclusions enforced both in Gemini prompt and programmatically via TMDB metadata
DEFAULT_EXCLUDED_COUNTRIES = ["IN"]  # ISO 3166-1 alpha-2 (e.g., "IN" = India)
DEFAULT_EXCLUDED_LANGUAGES = ["hi", "ta", "te"]  # ISO 639-1 (Hindi, Tamil, Telugu)
DEFAULT_EXCLUDED_NOTES = "No Indian/Bollywood movies, no slapstick, no reality TV."
