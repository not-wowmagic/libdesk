"""Build-time fetcher for the LibDesk seed book dataset (PR-S4a).

Fetches REAL bibliographic records (title/author/category/ISBN/source
id only -- no descriptions, covers, or other expressive metadata) from
Open Library and Project Gutenberg, maps each to exactly one category
from the shared taxonomy in ``seed_data.CATEGORIES``, dedupes, and
writes ``seed_books.jsonl`` + ``seed_books.provenance.json`` at the repo
root. Stdlib urllib only; never imported by the app. Raw responses are
cached under ``.fetch-cache/`` (gitignored) so reruns resume cheaply.

Rerunning may drift legitimately (source catalogs change daily); the
committed JSONL + provenance manifest are the canonical record of the
run that produced them. See seed_books.provenance.json for the exact
URLs/query templates used, retrieval date, and counts.

Sources (verified live 2026-12-11, see manifest dead-path entries):
- Open Library search: https://openlibrary.org/search.json with
  ?subject= / ?q= terms, fields incl. isbn/subject/language/ddc.
- Open Library subjects: https://openlibrary.org/subjects/<term>.json
- Gutenberg bulk catalog (successor of the moved pg_catalog feed):
  https://gutenberg.org/cache/epub/feeds/pg_catalog.csv.gz
  The CSV carries no download counts; download ranking is enriched
  from Gutendex popular pages (bounded, cached, failures tolerated).
"""

from __future__ import annotations

import argparse
import csv
import gzip
import hashlib
import io
import json
import re
import sys
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from seed_data import (  # noqa: E402
    CATEGORIES,
    SeedBookError,
    normalize_isbn13,
    primary_surname,
    title_key,
    validate_seed_books,
    work_key,
)

import ast as _ast  # canonical BOOKS are parsed, not imported: importing
# seed.py would pull support/werkzeug and break the stdlib-only rule.


def _load_canonical_books():
    tree = _ast.parse((REPO_ROOT / "seed.py").read_text(encoding="utf-8"))
    for node in tree.body:
        if (_ast.Assign) and isinstance(node, _ast.Assign) and \
                any(isinstance(t, _ast.Name) and t.id == "BOOKS" for t in node.targets):
            return [tuple(row) for row in _ast.literal_eval(node.value)]
    raise RuntimeError("BOOKS not found in seed.py")


CANONICAL_BOOKS = _load_canonical_books()

USER_AGENT = (
    "LibDeskSeedDataset/1.0 (build-time seed fetch for "
    "github.com/not-wowmagic/libdesk; stdlib urllib)"
)
OL_SEARCH_URL = "https://openlibrary.org/search.json"
OL_SUBJECTS_URL = "https://openlibrary.org/subjects/{term}.json"
PG_CATALOG_URL = "https://gutenberg.org/cache/epub/feeds/pg_catalog.csv.gz"
GUTENDEX_POPULAR_URL = "https://gutendex.com/books/?languages={lang}&sort=popular&page={page}"
MAPPING_VERSION = "s4a-mapping-1.0"
TARGET_TOTAL = 10000
MIN_TOTAL_FLOOR = 6000
MIN_PER_CATEGORY = 25
MAX_SHARE = 0.08
ANON_CAP_SHARE = 0.02
REQUEST_DELAY_S = 0.35
PAGE_SIZE = 100

# ---------------------------------------------------------------------------
# Per-category query table. Each entry: (ol_subject_terms, ol_keywords,
# pg_terms). OL subject terms feed search.json?subject= and the subjects
# endpoint (first term); keywords feed search.json?q= sorted by editions;
# pg_terms are local subject/bookshelf substring filters over the bulk
# Gutenberg catalog (yield counting; assignment is by the rule tables).
# ---------------------------------------------------------------------------
QUERIES = {
    "Computer Science": (["computer science", "computers"], ["computer science"], ["computer science", "computers"]),
    "Information Science": (["information science"], ["information science"], ["information science"]),
    "Library Science": (["library science", "libraries"], ["library science"], ["library science", "libraries"]),
    "Reference & Encyclopedias": (["reference books", "encyclopedias and dictionaries"], ["encyclopedia"], ["encyclopedias", "reference books"]),
    "Journalism & Publishing": (["journalism", "publishing"], ["journalism"], ["journalism", "publishing"]),
    "Books & Reading": (["books and reading"], ["books and reading"], ["books and reading", "bibliography"]),
    "General Knowledge & Miscellany": (["general knowledge"], ["general knowledge"], ["miscellanea", "general knowledge"]),
    "Philosophy": (["philosophy"], ["philosophy"], ["philosophy"]),
    "Ethics": (["ethics", "moral philosophy"], ["ethics"], ["ethics", "moral philosophy"]),
    "Logic": (["logic"], ["logic"], ["logic"]),
    "Psychology": (["psychology"], ["psychology"], ["psychology"]),
    "Mind & Cognition": (["cognition", "cognitive psychology"], ["cognition"], ["cognition", "cognitive"]),
    "Aesthetics": (["aesthetics"], ["aesthetics"], ["aesthetics"]),
    "Self-Help & Personal Development": (["self-help", "self actualization"], ["self-help"], ["conduct of life", "self actualization"]),
    "Religion & Spirituality": (["religion", "spirituality"], ["religion"], ["religion", "spirituality"]),
    "Christianity & Bible": (["christianity", "bible"], ["bible"], ["christianity", "bible"]),
    "World Religions": (["world religions", "comparative religion"], ["world religions"], ["comparative religion"]),
    "Mythology & Folklore": (["mythology", "folklore"], ["mythology"], ["mythology", "folklore"]),
    "Sociology": (["sociology"], ["sociology"], ["sociology"]),
    "Politics & Government": (["politics and government", "political science"], ["politics"], ["politics and government", "political science"]),
    "International Relations": (["international relations"], ["international relations"], ["international relations"]),
    "Economics": (["economics"], ["economics"], ["economics"]),
    "Business, Management & Marketing": (["business", "marketing"], ["business management"], ["business", "management", "marketing"]),
    "Finance & Accounting": (["finance", "accounting"], ["finance"], ["finance", "accounting"]),
    "Law": (["law"], ["law"], ["law"]),
    "Criminology": (["criminology", "criminal justice"], ["criminology"], ["criminology", "criminal justice"]),
    "Education": (["education"], ["education"], ["education"]),
    "Social Welfare": (["social welfare", "public welfare"], ["social welfare"], ["social welfare"]),
    "Military Science": (["military science", "military art"], ["military science"], ["military science", "military art", "warfare"]),
    "Linguistics": (["linguistics"], ["linguistics"], ["linguistics"]),
    "English Language & Grammar": (["english language", "grammar"], ["english grammar"], ["english language", "grammar"]),
    "Foreign Languages": (["foreign language study", "language learning"], ["language learning"], ["language study"]),
    "Rhetoric & Composition": (["rhetoric", "composition"], ["rhetoric"], ["rhetoric", "composition"]),
    "Writing & Communication": (["writing", "communication"], ["writing"], ["writing", "communication"]),
    "Translation Studies": (["translation"], ["translating"], ["translating", "translation"]),
    "Mathematics": (["mathematics"], ["mathematics"], ["mathematics"]),
    "Discrete Mathematics": (["discrete mathematics"], ["discrete mathematics"], ["discrete mathematics"]),
    "Statistics & Probability": (["statistics", "probability"], ["statistics"], ["statistics", "probability"]),
    "Physics": (["physics"], ["physics"], ["physics"]),
    "Chemistry": (["chemistry"], ["chemistry"], ["chemistry"]),
    "Biology & Life Sciences": (["biology", "life sciences"], ["biology"], ["biology", "zoology", "botany"]),
    "Genetics & Evolution": (["genetics", "evolution"], ["genetics"], ["genetics", "evolution"]),
    "Earth Science": (["earth sciences", "geology"], ["earth science"], ["earth sciences", "geology"]),
    "Astronomy": (["astronomy"], ["astronomy"], ["astronomy"]),
    "Environment & Nature": (["environment", "nature"], ["environment"], ["natural history", "nature"]),
    "Popular Science": (["popular science", "science"], ["popular science"], ["popular science"]),
    "Engineering": (["engineering"], ["engineering"], ["engineering"]),
    "Programming & Software Development": (["programming", "software development"], ["computer programming"], ["computer programming"]),
    "Biotechnology": (["biotechnology"], ["biotechnology"], ["biotechnology"]),
    "Medicine & Health": (["medicine", "health"], ["medicine"], ["medicine", "health"]),
    "Nursing & Public Health": (["nursing", "public health"], ["nursing"], ["nursing", "public health"]),
    "Agriculture": (["agriculture"], ["agriculture"], ["agriculture"]),
    "Food, Cooking & Nutrition": (["cooking", "nutrition"], ["cooking"], ["cooking", "nutrition"]),
    "Technology & Inventions": (["technology", "inventions"], ["technology"], ["technology", "inventions"]),
    "Transportation": (["transportation"], ["transportation"], ["transportation"]),
    "Art & Illustration": (["art", "illustration"], ["art"], ["art"]),
    "Architecture": (["architecture"], ["architecture"], ["architecture"]),
    "Photography": (["photography"], ["photography"], ["photography"]),
    "Music": (["music"], ["music"], ["music"]),
    "Film & Media Arts": (["motion pictures", "film"], ["film"], ["motion pictures"]),
    "Performing Arts & Theatre": (["theater", "performing arts"], ["theatre"], ["theater", "theatre"]),
    "Design": (["design"], ["design"], ["design"]),
    "Sports, Games & Recreation": (["sports", "games"], ["sports"], ["sports", "games", "recreation"]),
    "Gardening, Crafts & Hobbies": (["gardening", "crafts"], ["gardening"], ["gardening", "crafts"]),
    "Literature — American": (["american literature"], ["american literature"], ["american literature"]),
    "Literature — British": (["british literature", "english literature"], ["british literature"], ["british literature", "english literature"]),
    "Literature — European": (["european literature"], ["european literature"], ["european literature"]),
    "Literature — Asian": (["asian literature"], ["asian literature"], ["asian literature"]),
    "Literature — Philippine & Southeast Asian": (["philippine literature"], ["philippine literature"], ["philippine literature", "tagalog literature"]),
    "Classic Literature": (["classic literature"], ["classic literature"], ["classic literature", "classics"]),
    "Poetry": (["poetry"], ["poetry"], ["poetry"]),
    "Drama": (["drama", "plays"], ["drama"], ["drama"]),
    "Short Stories": (["short stories"], ["short stories"], ["short stories"]),
    "Essays, Letters & Criticism": (["essays", "letters"], ["essays"], ["essays", "letters", "criticism"]),
    "Humor & Satire": (["humor", "satire", "wit and humor"], ["humor"], ["wit and humor", "satire"]),
    "Literary Fiction": (["literary fiction"], ["literary fiction"], ["novels"]),
    "World History": (["world history"], ["world history"], ["world history"]),
    "Philippine History & Culture": (["philippine history", "philippines history"], ["philippine history"], ["philippines history", "philippine history"]),
    "Asian History": (["asian history"], ["asian history"], ["asian history"]),
    "European History": (["european history"], ["european history"], ["european history"]),
    "American History": (["united states history", "american history"], ["american history"], ["united states history"]),
    "Geography & Travel": (["geography", "travel"], ["geography"], ["geography", "travel"]),
    "Biography & Memoir": (["biography", "memoir"], ["biography"], ["biography"]),
    "Military History": (["military history"], ["military history"], ["military history", "warfare"]),
    "Archaeology & Antiquities": (["archaeology", "antiquities"], ["archaeology"], ["archaeology", "antiquities"]),
    "Local History & Genealogy": (["local history", "genealogy"], ["local history"], ["local history", "genealogy"]),
    "Mystery & Detective": (["detective and mystery stories"], ["detective mystery"], ["detective and mystery"]),
    "Science Fiction": (["science fiction"], ["science fiction"], ["science fiction"]),
    "Fantasy": (["fantasy fiction"], ["fantasy"], ["fantasy"]),
    "Horror": (["horror tales", "horror fiction"], ["horror"], ["ghost stories"]),
    "Romance": (["romance stories", "love stories"], ["romance novel"], ["love stories"]),
    "Thriller & Suspense": (["thriller stories", "suspense fiction"], ["thriller"], ["thriller", "suspense"]),
    "Historical Fiction": (["historical fiction"], ["historical fiction"], ["historical fiction"]),
    "Adventure Fiction": (["adventure stories", "adventure fiction"], ["adventure fiction"], ["adventure stories"]),
    "War & Spy Fiction": (["war stories", "spy stories"], ["war stories"], ["war stories"]),
    "Young Adult Fiction": (["young adult fiction"], ["young adult"], ["young adult"]),
    "Children's Literature": (["children's literature", "juvenile fiction"], ["children's literature"], ["children's stories", "juvenile fiction"]),
    "Comics & Graphic Novels": (["comics", "graphic novels"], ["graphic novels"], ["comic books", "graphic novels"]),
    "Study Skills & Learning": (["study skills", "learning"], ["study skills"], ["learning"]),
    "Careers & Work": (["careers", "vocations"], ["careers"], ["careers", "vocations"]),
    "Parenting & Family": (["parenting", "family"], ["parenting"], ["family life"]),
    "Language Arts & Readers": (["language arts", "readers"], ["language arts"], ["language arts", "readers"]),
}

# Extra language-targeted OL keyword probes (Spanish/Filipino kept where
# the source states a language; see filter below).
EXTRA_KEYWORD_QUERIES = [
    ("Literature — Philippine & Southeast Asian", "philippine literature language:fil"),
    ("Literature — Philippine & Southeast Asian", "tagalog literature"),
    ("Literature — European", "novela espanola language:spa"),
    ("Literature — British", "literatura inglesa language:spa"),
    ("Children's Literature", "cuentos infantiles language:spa"),
    ("Classic Literature", "clasicos literatura language:spa"),
    ("Poetry", "poesia espanola language:spa"),
    ("Philippine History & Culture", "filipinas historia language:spa"),
]

# ---------------------------------------------------------------------------
# Mapping rule tables (priority: fiction genre > Gutenberg bookshelf >
# subject-keyword patterns > Dewey/LoCC group). All matching is on
# normalized subject strings (lowercase, accents folded, punctuation ->
# space). Junk source tags are stoplisted before any rule runs.
# ---------------------------------------------------------------------------
STOPLIST_EXACT = {
    "accessible book", "protected daisy", "texts", "internet archive",
    "americana", "inlibrary", "printdisabled", "open library staff picks",
    "nyt bestseller", "new york times bestseller", "large type books",
    "reading materials", "high interest low vocabulary books",
    "books for new literates", "readers for new literates",
    "specimens", "miscellaneous", "general", "fiction general",
}
STOPLIST_PREFIXES = ("nyt:", "nyt ", "folder:", "open library")

FICTION_PATTERNS = [  # tie-break order only; scoring by hit count first
    ("Comics & Graphic Novels", ["comic book", "comics", "graphic novel", "comic strips"]),
    ("Science Fiction", ["science fiction", "sci fi", "science fiction films"]),
    ("Fantasy", ["fantasy fiction", "fantastic fiction", "fantasy", "imaginary voyages", "fairy tales"]),
    ("Horror", ["horror tales", "horror fiction", "horror", "ghost stories", "gothic fiction", "gothic tales", "weird fiction", "supernatural fiction", "tales of horror"]),
    ("Mystery & Detective", ["detective and mystery", "mystery and detective", "detective stories", "detective fiction", "mystery stories", "mystery fiction", "private investigators", "crime fiction", "murder mystery"]),
    ("Thriller & Suspense", ["thriller", "suspense fiction", "suspense novels"]),
    ("Romance", ["romance fiction", "romance stories", "romance novels", "love stories", "courtship fiction", "romance"]),
    ("Historical Fiction", ["historical fiction", "historical novels", "historical romance"]),
    ("War & Spy Fiction", ["war stories", "war fiction", "spy stories", "spy fiction", "espionage fiction", "espionage", "military fiction"]),
    ("Adventure Fiction", ["adventure stories", "adventure fiction", "adventure novels", "stories of adventure", "adventure and adventurers fiction", "adventure"]),
    ("Young Adult Fiction", ["young adult fiction", "young adult"]),
    ("Children's Literature", ["children s literature", "juvenile fiction", "children s stories", "children s fiction", "juvenile literature", "stories for children", "children s tales", "fairy tale"]),
]
FICTION_VETO_SUBSTRINGS = ("history and criticism", "criticism and interpretation",
                           "bibliography", "romance languages", "fantasy sports")

BOOKSHELF_MAP = {  # Gutenberg bookshelf (prefix-stripped) -> category
    "novels": "Literary Fiction",
    "classic literature": "Classic Literature",
    "classics of literature": "Classic Literature",
    "british literature": "Literature — British",
    "american literature": "Literature — American",
    "french literature": "Literature — European",
    "poetry": "Poetry",
    "short stories": "Short Stories",
    "plays films dramas": "Drama",
    "essays letters speeches": "Essays, Letters & Criticism",
    "humour": "Humor & Satire",
    "humor": "Humor & Satire",
    "historical novels": "Historical Fiction",
    "adventure": "Adventure Fiction",
    "romance": "Romance",
    "crime thrillers and mystery": "Mystery & Detective",
    "children young adult reading": "Children's Literature",
    "biographies": "Biography & Memoir",
    "history american": "American History",
    "history british": "European History",
    "history european": "European History",
    "history modern 1750": "World History",
    "history early modern c 1450 1750": "World History",
    "history ancient": "World History",
    "history other": "World History",
    "history warfare": "Military History",
    "history religious": "World Religions",
    "travel writing": "Geography & Travel",
    "nature gardening animals": "Environment & Nature",
    "mythology legends folklore": "Mythology & Folklore",
    "religion spirituality": "Religion & Spirituality",
    "philosophy ethics": "Philosophy",
    "politics": "Politics & Government",
    "art": "Art & Illustration",
    "archaeology anthropology": "Archaeology & Antiquities",
    "science biology": "Biology & Life Sciences",
    "teaching education": "Education",
    "law criminology": "Law",
    "science fiction": "Science Fiction",
}

# Ordered specific -> generic. First hit across all subjects wins within
# this tier (subjects are scanned in source order per rule).
SUBJECT_RULES = [
    ("Literature — Philippine & Southeast Asian", ["philippine literature", "filipino literature", "tagalog literature", "philippine drama", "philippine poetry", "philippine short stories"]),
    ("Philippine History & Culture", ["philippines history", "philippine history", "history philippine islands", "spanish philippines"]),
    ("Discrete Mathematics", ["discrete mathematics"]),
    ("Statistics & Probability", ["statistics", "probability distribution", "chance ---- mathematics"]),
    ("Programming & Software Development", ["computer programming", "software development", "programming languages"]),
    ("Computer Science", ["computer science", "computers ---- programming", "electronic digital computers"]),
    ("Library Science", ["library science", "library administration", "librarianship"]),
    ("Information Science", ["information science", "information storage and retrieval", "information services"]),
    ("Reference & Encyclopedias", ["encyclopedias and dictionaries", "reference books"]),
    ("Journalism & Publishing", ["journalism", "publishing industry", "book industries"]),
    ("Books & Reading", ["books and reading", "reading habits", "bibliography"]),
    ("Logic", ["logic symbolic and mathematical", "logic"]),
    ("Ethics", ["ethics", "moral philosophy"]),
    ("Aesthetics", ["aesthetics"]),
    ("Mind & Cognition", ["cognition", "cognitive psychology", "thought and thinking"]),
    ("Psychology", ["psychology"]),
    ("Self-Help & Personal Development", ["self actualization", "self actualisation", "self help", "self-help", "personal growth", "success"]),
    ("Christianity & Bible", ["christianity", "bible criticism", "theology doctrinal"]),
    ("World Religions", ["world religions", "comparative religion", "religions"]),
    ("Mythology & Folklore", ["mythology", "folklore", "fairy tales"]),
    ("Religion & Spirituality", ["religion", "spirituality", "spiritual life"]),
    ("Philosophy", ["philosophy"]),
    ("Criminology", ["criminology", "criminal justice", "police --- fiction", "police science"]),
    ("International Relations", ["international relations", "foreign relations"]),
    ("Politics & Government", ["politics and government", "political science", "state the"]),
    ("Finance & Accounting", ["finance", "accounting", "investments"]),
    ("Business, Management & Marketing", ["marketing", "management", "business administration", "advertising"]),
    ("Economics", ["economics", "capitalism", "free enterprise"]),
    ("Social Welfare", ["social welfare", "public welfare", "social work"]),
    ("Education", ["education", "teaching", "study and teaching"]),
    ("Military Science", ["military science", "military art and science", "art of war"]),
    ("Sociology", ["sociology", "social classes"]),
    ("English Language & Grammar", ["english language grammar", "english grammar", "grammar english"]),
    ("Translation Studies", ["translating", "translation studies", "translators"]),
    ("Rhetoric & Composition", ["rhetoric", "composition writing", "essay writing"]),
    ("Writing & Communication", ["authorship", "writing", "communication"]),
    ("Foreign Languages", ["foreign language study", "language learning", "modern languages"]),
    ("Linguistics", ["linguistics", "philology", "grammar comparative"]),
    ("Genetics & Evolution", ["genetics", "evolution biology", "heredity"]),
    ("Biology & Life Sciences", ["biology", "zoology", "botany", "life sciences"]),
    ("Astronomy", ["astronomy", "planets", "stars"]),
    ("Physics", ["physics"]),
    ("Chemistry", ["chemistry"]),
    ("Earth Science", ["earth sciences", "geology", "geological"]),
    ("Environment & Nature", ["natural history", "environmental protection", "nature conservation", "ecology"]),
    ("Mathematics", ["mathematics"]),
    ("Popular Science", ["popular science", "science miscellanea"]),
    ("Biotechnology", ["biotechnology"]),
    ("Nursing & Public Health", ["nursing", "public health"]),
    ("Medicine & Health", ["medicine", "health", "diseases", "medical care"]),
    ("Agriculture", ["agriculture", "farming"]),
    ("Food, Cooking & Nutrition", ["nutrition", "cooking", "food", "diet"]),
    ("Transportation", ["transportation", "railroads", "automobiles"]),
    ("Technology & Inventions", ["inventions", "technology"]),
    ("Engineering", ["engineering"]),
    ("Photography", ["photography"]),
    ("Architecture", ["architecture"]),
    ("Design", ["design", "graphic design", "interior decoration"]),
    ("Art & Illustration", ["illustration", "art", "painting", "drawing"]),
    ("Music", ["music"]),
    ("Film & Media Arts", ["motion pictures", "cinema", "film"]),
    ("Performing Arts & Theatre", ["theater", "theatre", "performing arts", "stage and theater"]),
    ("Sports, Games & Recreation", ["sports", "games", "recreation", "athletics", "martial arts"]),
    ("Gardening, Crafts & Hobbies", ["gardening", "handicraft", "crafts", "hobbies"]),
    ("Military History", ["military history", "warfare", "battles"]),
    ("Archaeology & Antiquities", ["archaeology", "antiquities", "excavations"]),
    ("Local History & Genealogy", ["genealogy", "local history"]),
    ("Geography & Travel", ["geography", "travel", "voyages and travels", "description and travel"]),
    ("American History", ["united states history", "american history", "united states --- history"]),
    ("European History", ["european history", "europe history", "great britain history", "england history"]),
    ("Asian History", ["asian history", "asia history", "china history", "japan history", "india history"]),
    ("World History", ["world history"]),
    ("Biography & Memoir", ["biography", "memoirs", "autobiography"]),
    ("Literature — American", ["american literature", "united states literature"]),
    ("Literature — British", ["british literature", "english literature", "english fiction", "british fiction"]),
    ("Literature — European", ["european literature", "french literature", "german literature", "russian literature", "italian literature", "spanish literature"]),
    ("Literature — Asian", ["asian literature", "japanese literature", "chinese literature", "indian literature"]),
    ("Classic Literature", ["classic literature", "classics"]),
    ("Poetry", ["poetry", "poems", "verse"]),
    ("Drama", ["drama", "plays", "theater plays"]),
    ("Short Stories", ["short stories"]),
    ("Humor & Satire", ["wit and humor", "humor", "satire", "humorous stories"]),
    ("Essays, Letters & Criticism", ["essays", "letters", "literary criticism", "criticism"]),
    ("Literary Fiction", ["literary fiction", "fiction"]),
    ("Study Skills & Learning", ["study skills", "learning", "memory improvement"]),
    ("Careers & Work", ["careers", "vocations", "occupations", "job hunting"]),
    ("Parenting & Family", ["parenting", "family life", "child rearing"]),
    ("Language Arts & Readers", ["language arts", "readers", "reading comprehension"]),
]

DEWEY_RANGES = [  # (lo, hi inclusive on first-3-digit int, category)
    (4, 6, "Computer Science"), (20, 29, "Library Science"),
    (30, 39, "Reference & Encyclopedias"), (70, 79, "Journalism & Publishing"),
    (0, 3, "General Knowledge & Miscellany"), (7, 19, "Computer Science"),
    (80, 89, "Essays, Letters & Criticism"), (90, 99, "General Knowledge & Miscellany"),
    (150, 159, "Psychology"), (160, 169, "Logic"), (170, 179, "Ethics"),
    (100, 149, "Philosophy"), (180, 199, "Philosophy"),
    (220, 229, "Christianity & Bible"), (290, 299, "World Religions"),
    (200, 219, "Religion & Spirituality"), (230, 289, "Religion & Spirituality"),
    (310, 319, "Statistics & Probability"), (327, 327, "International Relations"),
    (350, 359, "Politics & Government"), (360, 369, "Social Welfare"),
    (370, 379, "Education"), (330, 339, "Economics"), (340, 349, "Law"),
    (380, 389, "Business, Management & Marketing"), (390, 399, "Mythology & Folklore"),
    (300, 309, "Sociology"), (320, 326, "Politics & Government"), (328, 329, "Politics & Government"),
    (420, 429, "English Language & Grammar"), (400, 419, "Linguistics"),
    (430, 499, "Foreign Languages"),
    (510, 510, "Mathematics"), (511, 511, "Discrete Mathematics"),
    (519, 519, "Statistics & Probability"), (512, 518, "Mathematics"),
    (530, 539, "Physics"), (540, 549, "Chemistry"), (550, 559, "Earth Science"),
    (500, 509, "Popular Science"), (520, 529, "Astronomy"),
    (560, 599, "Biology & Life Sciences"),
    (610, 619, "Medicine & Health"), (630, 639, "Agriculture"),
    (640, 649, "Food, Cooking & Nutrition"),
    (650, 659, "Business, Management & Marketing"),
    (660, 669, "Technology & Inventions"), (600, 609, "Engineering"),
    (620, 629, "Engineering"), (670, 699, "Engineering"),
    (710, 719, "Architecture"), (720, 729, "Architecture"),
    (740, 749, "Design"), (770, 779, "Photography"), (780, 789, "Music"),
    (791, 791, "Film & Media Arts"), (792, 792, "Performing Arts & Theatre"),
    (793, 799, "Sports, Games & Recreation"), (790, 790, "Sports, Games & Recreation"),
    (700, 709, "Art & Illustration"), (730, 739, "Art & Illustration"),
    (750, 769, "Art & Illustration"),
    (810, 819, "Literature — American"), (820, 829, "Literature — British"),
    (830, 889, "Literature — European"), (890, 899, "Literature — Asian"),
    (800, 809, "Literary Fiction"),
    (910, 919, "Geography & Travel"), (920, 929, "Biography & Memoir"),
    (940, 949, "European History"), (959, 959, "Philippine History & Culture"),
    (950, 958, "Asian History"),
    (960, 969, "World History"), (970, 979, "American History"),
    (900, 909, "World History"), (930, 939, "World History"),
    (980, 999, "World History"),
]
LOCC_PREFIX_MAP = [
    ("BS", "Christianity & Bible"), ("BL", "Religion & Spirituality"),
    ("BM", "World Religions"), ("BV", "Christianity & Bible"),
    ("HB", "Economics"), ("HC", "Economics"), ("HD", "Business, Management & Marketing"),
    ("HE", "Transportation"), ("HG", "Finance & Accounting"),
    ("HQ", "Parenting & Family"), ("HV", "Social Welfare"), ("HX", "Politics & Government"),
    ("JA", "Politics & Government"), ("JX", "International Relations"), ("JZ", "International Relations"),
    ("NA", "Architecture"), ("NK", "Design"),
    ("QA", "Mathematics"), ("QB", "Astronomy"), ("QC", "Physics"), ("QD", "Chemistry"),
    ("QE", "Earth Science"), ("QH", "Biology & Life Sciences"), ("QP", "Biology & Life Sciences"),
    ("QR", "Biology & Life Sciences"), ("RT", "Nursing & Public Health"),
    ("TD", "Environment & Nature"), ("TF", "Transportation"), ("TL", "Transportation"),
    ("TP", "Technology & Inventions"), ("TR", "Photography"), ("TT", "Gardening, Crafts & Hobbies"),
    ("TX", "Food, Cooking & Nutrition"),
    ("PA", "Classic Literature"), ("PE", "English Language & Grammar"),
    ("PN", "Essays, Letters & Criticism"), ("PQ", "Literature — European"),
    ("PR", "Literature — British"), ("PS", "Literature — American"),
    ("PT", "Literature — European"), ("PL", "Literature — Asian"),
    ("PZ", "Literary Fiction"), ("PH", "Foreign Languages"),
    ("PB", "Foreign Languages"), ("PF", "Foreign Languages"), ("PG", "Literature — European"),
    ("A", "General Knowledge & Miscellany"), ("B", "Philosophy"), ("C", "World History"),
    ("D", "World History"), ("E", "American History"), ("F", "American History"),
    ("G", "Geography & Travel"), ("H", "Sociology"), ("J", "Politics & Government"),
    ("K", "Law"), ("L", "Education"), ("M", "Music"), ("N", "Art & Illustration"),
    ("P", "Literature — American"), ("Q", "Popular Science"), ("R", "Medicine & Health"),
    ("S", "Agriculture"), ("T", "Engineering"), ("U", "Military Science"),
    ("V", "Transportation"), ("Z", "Library Science"),
]

# Merge parents (only used when a category verifies <25 books). Every
# category has a parent; chains end at General Knowledge & Miscellany.
MERGE_PARENT = {
    "Computer Science": "Information Science", "Information Science": "General Knowledge & Miscellany",
    "Library Science": "Information Science", "Reference & Encyclopedias": "General Knowledge & Miscellany",
    "Journalism & Publishing": "General Knowledge & Miscellany", "Books & Reading": "Library Science",
    "General Knowledge & Miscellany": "General Knowledge & Miscellany",
    "Philosophy": "General Knowledge & Miscellany", "Ethics": "Philosophy", "Logic": "Philosophy",
    "Psychology": "Philosophy", "Mind & Cognition": "Psychology", "Aesthetics": "Philosophy",
    "Self-Help & Personal Development": "Psychology", "Religion & Spirituality": "Philosophy",
    "Christianity & Bible": "Religion & Spirituality", "World Religions": "Religion & Spirituality",
    "Mythology & Folklore": "Religion & Spirituality",
    "Sociology": "General Knowledge & Miscellany", "Politics & Government": "Sociology",
    "International Relations": "Politics & Government", "Economics": "Sociology",
    "Business, Management & Marketing": "Economics", "Finance & Accounting": "Economics",
    "Law": "Sociology", "Criminology": "Law", "Education": "Sociology",
    "Social Welfare": "Sociology", "Military Science": "Politics & Government",
    "Linguistics": "General Knowledge & Miscellany", "English Language & Grammar": "Linguistics",
    "Foreign Languages": "Linguistics", "Rhetoric & Composition": "Writing & Communication",
    "Writing & Communication": "Linguistics", "Translation Studies": "Linguistics",
    "Mathematics": "Popular Science", "Discrete Mathematics": "Mathematics",
    "Statistics & Probability": "Mathematics", "Physics": "Popular Science",
    "Chemistry": "Popular Science", "Biology & Life Sciences": "Popular Science",
    "Genetics & Evolution": "Biology & Life Sciences", "Earth Science": "Popular Science",
    "Astronomy": "Popular Science", "Environment & Nature": "Biology & Life Sciences",
    "Popular Science": "General Knowledge & Miscellany",
    "Engineering": "Popular Science", "Programming & Software Development": "Computer Science",
    "Biotechnology": "Engineering", "Medicine & Health": "Engineering",
    "Nursing & Public Health": "Medicine & Health", "Agriculture": "Engineering",
    "Food, Cooking & Nutrition": "Agriculture", "Technology & Inventions": "Engineering",
    "Transportation": "Engineering",
    "Art & Illustration": "Popular Science", "Architecture": "Art & Illustration",
    "Photography": "Art & Illustration", "Music": "Art & Illustration",
    "Film & Media Arts": "Art & Illustration", "Performing Arts & Theatre": "Art & Illustration",
    "Design": "Art & Illustration", "Sports, Games & Recreation": "Art & Illustration",
    "Gardening, Crafts & Hobbies": "Art & Illustration",
    "Literature — American": "Literary Fiction", "Literature — British": "Literary Fiction",
    "Literature — European": "Literary Fiction", "Literature — Asian": "Literary Fiction",
    "Literature — Philippine & Southeast Asian": "Literary Fiction",
    "Classic Literature": "Literary Fiction", "Poetry": "Literary Fiction",
    "Drama": "Literary Fiction", "Short Stories": "Literary Fiction",
    "Essays, Letters & Criticism": "Literary Fiction", "Humor & Satire": "Literary Fiction",
    "Literary Fiction": "General Knowledge & Miscellany",
    "World History": "General Knowledge & Miscellany",
    "Philippine History & Culture": "Asian History", "Asian History": "World History",
    "European History": "World History", "American History": "World History",
    "Geography & Travel": "World History", "Biography & Memoir": "World History",
    "Military History": "World History", "Archaeology & Antiquities": "World History",
    "Local History & Genealogy": "Geography & Travel",
    "Mystery & Detective": "Literary Fiction", "Science Fiction": "Literary Fiction",
    "Fantasy": "Literary Fiction", "Horror": "Literary Fiction", "Romance": "Literary Fiction",
    "Thriller & Suspense": "Literary Fiction", "Historical Fiction": "Literary Fiction",
    "Adventure Fiction": "Literary Fiction", "War & Spy Fiction": "Literary Fiction",
    "Young Adult Fiction": "Literary Fiction", "Children's Literature": "Literary Fiction",
    "Comics & Graphic Novels": "Literary Fiction",
    "Study Skills & Learning": "Education", "Careers & Work": "Business, Management & Marketing",
    "Parenting & Family": "Self-Help & Personal Development",
    "Language Arts & Readers": "Education",
}

CANONICAL_CATEGORY_MAP = {  # seed.py BOOKS category -> taxonomy
    "Discrete Mathematics": "Discrete Mathematics", "Logic": "Logic",
    "Set Theory": "Mathematics", "Proofs": "Mathematics",
    "Databases": "Computer Science", "Information Systems": "Information Science",
    "Algorithms": "Computer Science", "Software Engineering": "Programming & Software Development",
    "Networks": "Computer Science", "Operating Systems": "Computer Science",
    "Data Science": "Computer Science", "Python": "Programming & Software Development",
    "Statistics": "Statistics & Probability", "Study Skills": "Study Skills & Learning",
    "Writing": "Writing & Communication",
}

ALLOWED_OL_LANGUAGES = {"eng", "spa", "fil", "tgl"}
ALLOWED_PG_LANGUAGES = {"en", "es", "tl", "fil"}

DEAD_PATHS_TRIED = [
    "https://www.gutenberg.org/cache/resources/feeds/pg_catalog.csv -> HTTP 404 (probed 2026-12-11)",
    "https://www.gutenberg.org/cache/resources/feeds/pg_catalog.rdf.bz2 -> HTTP 404 (probed 2026-12-11)",
    "https://www.gutenberg.org/metadata/catalog/pg_catalog.csv -> HTTP 404 (probed 2026-12-11)",
    "Gutendex ?topic= and ?ids= lookups: HTTP 200 but 40-105s per request (measured 2026-12-11); used only for bounded popular-page enrichment",
]


def norm(text):
    folded = unicodedata.normalize("NFKD", str(text or ""))
    folded = folded.encode("ascii", "ignore").decode("ascii").lower()
    folded = re.sub(r"[^a-z0-9]+", " ", folded)
    return " ".join(folded.split())


def clean_subjects(raw_subjects):
    out, seen = [], set()
    for raw in raw_subjects or []:
        n = norm(raw)
        if not n or n in STOPLIST_EXACT or n in seen:
            continue
        if any(n.startswith(p) for p in STOPLIST_PREFIXES):
            continue
        seen.add(n)
        out.append((raw, n))
    return out


def valid_isbns(raw_list):
    out = []
    for value in raw_list or []:
        try:
            got = normalize_isbn13(str(value))
        except SeedBookError:
            continue
        if got and got not in out:
            out.append(got)
    return out


class Fetcher:
    def __init__(self, cache_dir, gutendex_pages=8):
        self.cache_dir = Path(cache_dir)
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.gutendex_pages = gutendex_pages
        self.stats = Counter()
        self.dead_paths = list(DEAD_PATHS_TRIED)
        self._last_request_at = 0.0

    def fetch(self, url, timeout=45, retries=4, use_cache=True):
        cache_path = None
        if use_cache:
            key = hashlib.sha256(url.encode()).hexdigest()[:24]
            cache_path = self.cache_dir / f"{key}.body"
            if cache_path.exists():
                self.stats["cache_hits"] += 1
                return cache_path.read_bytes()
        wait = REQUEST_DELAY_S - (time.monotonic() - self._last_request_at)
        if wait > 0:
            time.sleep(wait)
        last_exc = None
        for attempt in range(retries):
            try:
                req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
                self.stats["requests"] += 1
                self._last_request_at = time.monotonic()
                with urllib.request.urlopen(req, timeout=timeout) as resp:
                    body = resp.read()
                if cache_path is not None:
                    cache_path.write_bytes(body)
                return body
            except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError, OSError) as exc:
                last_exc = exc
                self.stats["retries"] += 1
                status = getattr(exc, "code", None)
                if status == 404:
                    self.dead_paths.append(f"{url} -> HTTP 404")
                    return None
                if attempt + 1 < retries:
                    time.sleep(min(30.0, 1.5 * (2 ** attempt)))
        self.dead_paths.append(f"{url} -> {type(last_exc).__name__}: {last_exc}")
        return None

    def fetch_json(self, url, timeout=45, retries=4):
        body = self.fetch(url, timeout=timeout, retries=retries)
        if body is None:
            return None
        try:
            return json.loads(body.decode("utf-8", "replace"))
        except json.JSONDecodeError:
            self.dead_paths.append(f"{url} -> invalid JSON")
            return None


# ---------------------------------------------------------------------------
# Candidate records (internal dicts before mapping/selection)
# ---------------------------------------------------------------------------
def new_candidate(source, source_id):
    return {
        "source": source, "source_id": source_id, "title": "", "author": "",
        "anonymous": False, "subjects": [], "bookshelves": [], "ddc": [],
        "locc": [], "languages": [], "isbn_candidates": [],
        "edition_count": 0, "ratings_count": 0, "downloads": None,
        "text_no": 0,
    }


def merge_into(dst, src):
    if src["title"] and not dst["title"]:
        dst["title"] = src["title"]
    if src["author"] and (not dst["author"] or (dst["anonymous"] and not src["anonymous"])):
        dst["author"], dst["anonymous"] = src["author"], src["anonymous"]
    for key in ("subjects", "bookshelves", "ddc", "locc", "languages"):
        have = {norm(x) for x in dst[key]}
        for item in src[key]:
            if norm(item) not in have:
                dst[key].append(item)
                have.add(norm(item))
    for isbn in src["isbn_candidates"]:
        if isbn not in dst["isbn_candidates"]:
            dst["isbn_candidates"].append(isbn)
    dst["edition_count"] = max(dst["edition_count"], src["edition_count"])
    dst["ratings_count"] = max(dst["ratings_count"], src["ratings_count"])
    if dst["downloads"] is None:
        dst["downloads"] = src["downloads"]


def rank_score(cand):
    if cand["source"] == "open_library":
        return (cand["isbn_candidates"], cand["edition_count"] * 1000 + cand["ratings_count"])
    return ([], cand["downloads"] if cand["downloads"] is not None else -1)


def map_category(cand):
    """Return category or None. Priority per Decision 3."""
    subjects = clean_subjects(cand["subjects"])
    normed = [n for _, n in subjects]
    # 1. Fiction genre scoring.
    scores = Counter()
    for _, n in subjects:
        if any(v in n for v in FICTION_VETO_SUBSTRINGS):
            continue
        for idx, (category, needles) in enumerate(FICTION_PATTERNS):
            if any(needle in n for needle in needles):
                scores[category] += 1
    if scores:
        best = max(scores.values())
        for category, _ in FICTION_PATTERNS:
            if scores.get(category) == best:
                return category
    # 2. Gutenberg bookshelf.
    for shelf in cand["bookshelves"]:
        key = norm(shelf.removeprefix("Category:").strip())
        key = norm(key)
        if key in BOOKSHELF_MAP:
            return BOOKSHELF_MAP[key]
    # 3. Subject-keyword patterns (specific -> generic). The bare
    # needle "art" matches whole tokens only, so "Artificial
    # intelligence"/"Earthquakes" do not shelve as art.
    for category, needles in SUBJECT_RULES:
        def _hit(n, needles=needles):
            tokens = set(n.split())
            for needle in needles:
                if needle in ("art", "arts"):
                    # "Martial arts" shelves as sport, not art.
                    if tokens & {"art", "arts"} and "martial" not in tokens:
                        return True
                elif needle in n:
                    return True
            return False
        if any(_hit(n) for n in normed):
            return category
    # 4. Dewey group (OL ddc, then PG LoCC).
    for raw in cand["ddc"]:
        m = re.match(r"\s*(\d{1,3})", str(raw))
        if not m:
            continue
        hundred = int(m.group(1))
        for lo, hi, category in DEWEY_RANGES:
            if lo <= hundred <= hi:
                return category
    for raw in cand["locc"]:
        code = str(raw).strip().upper()
        if code.startswith("DS") and re.match(r"DS\d{3}", code):
            num = int(re.match(r"DS(\d{3})", code).group(1))
            if 681 <= num <= 689:
                return "Philippine History & Culture"
        for prefix, category in LOCC_PREFIX_MAP:
            if code.startswith(prefix):
                return category
    return None


def _strip_author_dates(part):
    """Remove parentheticals and lifedate tokens glued to name parts
    ('Grady 1951-', '428? BCE-348? BCE', 'Doe, 1900-1980')."""
    if re.fullmatch(r"(?:ca\.?|c\.?)?\s*[-–—]?\s*\d{1,4}\s*\??\s*"
                    r"(?:BCE|BC|CE|AD)?\s*[-–—]?", part.strip()):
        return ""
    part = re.sub(r"\([^)]*\)", " ", part)
    part = re.sub(
        r"\b\d{1,4}\s*\??\s*(?:BCE|BC|CE|AD)?\s*[-–—]\s*\d{0,4}\s*\??\s*"
        r"(?:BCE|BC|CE|AD)?(?=\s|$)", " ", part)
    part = re.sub(r"\b\d{1,4}\s*\??\s*(?:BCE|BC|CE|AD)\b", " ", part)
    part = re.sub(r"\b(?:ca|c)\.\s*\d{1,4}\b", " ", part)
    part = re.sub(r"\bactive\s+\d{1,2}(?:st|nd|rd|th)\s+century"
                  r"\s*(?:B\.?C\.?|A\.?D\.?|CE)?\b", " ", part)
    part = re.sub(r"\s\d{3,4}\??\s*$", "", part)
    part = re.sub(r"\s*[-–—]\s*\d{1,4}\s*(?:BCE|BC|CE|AD)?\s*$", "", part)
    part = re.sub(r"[-–—]\d{3,4}\s*$", "", part)
    return " ".join(part.split()).strip(" -.,?")


def clean_pg_author(raw):
    segments = [s.strip() for s in str(raw or "").split(";") if s.strip()]
    first_anon = False
    for seg in segments:
        # Strip bracketed/parenthetical matter at segment level first:
        # a comma inside parentheses must not split the name apart.
        seg = re.sub(r"\[[^\]]*\]", " ", seg)
        seg = re.sub(r"\([^)]*\)", " ", seg).strip()
        if not seg:
            continue
        if norm(seg).startswith("anonymous"):
            first_anon = True
            continue
        parts = []
        for piece in seg.split(","):
            cleaned = _strip_author_dates(piece.strip())
            if cleaned:
                parts.append(cleaned)
        if not parts:
            continue
        if len(parts) >= 2:
            display = " ".join(parts[1:]) + " " + parts[0]
        else:
            display = parts[0]
        display = " ".join(display.split())
        if display:
            return display, False
    if first_anon:
        return "Anonymous", True
    return "", False


def clean_pg_title(raw):
    title = str(raw or "").replace("\r\n", ": ").replace("\n", ": ").replace("\r", ": ")
    return " ".join(title.split()).strip()


def harvest_ol_search(fetcher, params, pool, stats):
    url = OL_SEARCH_URL + "?" + urllib.parse.urlencode(params)
    obj = fetcher.fetch_json(url)
    if not obj or "docs" not in obj:
        stats["ol_search_failed_pages"] += 1
        return 0
    stats["ol_search_pages"] += 1
    got = 0
    for doc in obj["docs"]:
        key = str(doc.get("key") or "")
        work = key.removeprefix("/works/")
        if not re.fullmatch(r"OL\d+W", work):
            continue
        cand = new_candidate("open_library", work)
        cand["title"] = " ".join(str(doc.get("title") or "").split()).strip()
        authors = [a for a in (doc.get("author_name") or []) if str(a).strip()]
        if authors:
            cand["author"] = " ".join(str(authors[0]).split()).strip()
            cand["anonymous"] = norm(cand["author"]) == "anonymous"
        cand["subjects"] = [str(s) for s in (doc.get("subject") or [])]
        cand["languages"] = [str(x).lower() for x in (doc.get("language") or [])]
        cand["ddc"] = [str(x) for x in (doc.get("ddc") or [])]
        cand["isbn_candidates"] = valid_isbns(doc.get("isbn") or [])
        cand["edition_count"] = int(doc.get("edition_count") or 0)
        cand["ratings_count"] = int(doc.get("ratings_count") or 0)
        existing = pool.get(("open_library", work))
        if existing:
            merge_into(existing, cand)
            stats["ol_merged_by_source_id"] += 1
        else:
            pool[("open_library", work)] = cand
        got += 1
    return got


def harvest_ol_subjects(fetcher, term, offset, pool, stats):
    url = OL_SUBJECTS_URL.format(term=urllib.parse.quote(term, safe=""))
    url += f"?limit={PAGE_SIZE}&offset={offset}"
    obj = fetcher.fetch_json(url)
    if not obj or "works" not in obj:
        stats["ol_subjects_failed_pages"] += 1
        return 0
    stats["ol_subjects_pages"] += 1
    got = 0
    for doc in obj["works"]:
        key = str(doc.get("key") or "")
        work = key.removeprefix("/works/")
        if not re.fullmatch(r"OL\d+W", work):
            continue
        cand = new_candidate("open_library", work)
        cand["title"] = " ".join(str(doc.get("title") or "").split()).strip()
        authors = [a.get("name") for a in (doc.get("authors") or []) if a.get("name")]
        if authors:
            cand["author"] = " ".join(str(authors[0]).split()).strip()
            cand["anonymous"] = norm(cand["author"]) == "anonymous"
        cand["subjects"] = [str(s) for s in (doc.get("subject") or [])]
        cand["edition_count"] = int(doc.get("edition_count") or 0)
        existing = pool.get(("open_library", work))
        if existing:
            merge_into(existing, cand)
            stats["ol_merged_by_source_id"] += 1
        else:
            pool[("open_library", work)] = cand
        got += 1
    return got


def harvest_gutenberg(fetcher, pool, stats):
    stats["pg_catalog_downloads"] += 1
    body = fetcher.fetch(PG_CATALOG_URL, timeout=180, use_cache=True)
    if body is None:
        return 0
    try:
        text = gzip.decompress(body).decode("utf-8", "replace")
    except (OSError, EOFError):
        text = body.decode("utf-8", "replace")
    reader = csv.DictReader(io.StringIO(text))
    stats["pg_rows_total"] += 0
    kept = 0
    for row in reader:
        stats["pg_rows_total"] += 1
        if (row.get("Type") or "").strip() != "Text":
            stats["excl_pg_non_text"] += 1
            continue
        langs = [x.strip().lower() for x in (row.get("Language") or "").split(";") if x.strip()]
        if langs and not set(langs) & ALLOWED_PG_LANGUAGES:
            stats["excl_pg_language"] += 1
            continue
        try:
            text_no = int(row.get("Text#") or 0)
        except ValueError:
            continue
        cand = new_candidate("project_gutenberg", f"GUT-{text_no}")
        cand["text_no"] = text_no
        cand["title"] = clean_pg_title(row.get("Title"))
        cand["author"], cand["anonymous"] = clean_pg_author(row.get("Authors"))
        cand["subjects"] = [s.strip() for s in (row.get("Subjects") or "").split(";") if s.strip()]
        cand["bookshelves"] = [s.strip() for s in (row.get("Bookshelves") or "").split(";") if s.strip()]
        cand["locc"] = [s.strip() for s in (row.get("LoCC") or "").split(";") if s.strip()]
        cand["languages"] = langs
        pool[("project_gutenberg", cand["source_id"])] = cand
        kept += 1
    stats["pg_candidates_kept"] += kept
    return kept


def enrich_gutenberg_downloads(fetcher, pool, pages, stats):
    found = 0
    for lang in ("en", "es"):
        for page in range(1, pages + 1):
            url = GUTENDEX_POPULAR_URL.format(lang=lang, page=page)
            obj = fetcher.fetch_json(url, timeout=90, retries=2)
            if not obj or "results" not in obj:
                stats["gutendex_failed_pages"] += 1
                fetcher.dead_paths.append(f"{url} -> enrichment page unavailable")
                continue
            stats["gutendex_pages_ok"] += 1
            for book in obj["results"]:
                cand = pool.get(("project_gutenberg", f"GUT-{book.get('id')}"))
                if cand is not None and isinstance(book.get("download_count"), int):
                    cand["downloads"] = book["download_count"]
                    found += 1
    stats["gutendex_downloads_matched"] = found


def pg_query_yields(pool):
    """Per-category Gutenberg yield: kept PG texts whose subjects or
    bookshelves contain the category's pg_terms (the local filter
    over the bulk catalog; category assignment stays rule-based)."""
    prep = []
    for cand in pool.values():
        if cand["source"] == "project_gutenberg":
            prep.append((norm(" ".join(cand["subjects"])),
                         norm(" ".join(cand["bookshelves"]))))
    yields = {}
    for cat in CATEGORIES:
        terms = [norm(t) for t in QUERIES[cat][2]]
        yields[cat] = sum(
            1 for subj, shelf in prep
            if any(term in subj or term in shelf for term in terms))
    return yields


def build_canonical(fetcher, stats):
    """Canonical 40 from seed.BOOKS: unchanged title/author, category
    remapped to taxonomy, ISBN verified via Open Library search."""
    records, outcomes = [], []
    used_isbns = set()
    used_ids = set()
    for idx, (title, author, legacy_category) in enumerate(CANONICAL_BOOKS, 1):
        category = CANONICAL_CATEGORY_MAP.get(legacy_category, legacy_category)
        surname = primary_surname(author)
        fields = "key,title,author_name,edition_count,isbn"
        params = {"title": title, "author": surname, "limit": 10, "fields": fields}
        url = OL_SEARCH_URL + "?" + urllib.parse.urlencode(params)
        obj = fetcher.fetch_json(url)
        chosen_isbn, chosen_id, reason = None, None, "no Open Library match"
        number_words = {"one": "1", "two": "2", "three": "3", "four": "4",
                        "five": "5", "six": "6", "seven": "7", "eight": "8",
                        "nine": "9", "ten": "10"}

        def title_tokens(text):
            return {number_words.get(tok, tok) for tok in title_key(text).split()}

        def find_matches(docs):
            ctoks = title_tokens(title)
            found = []
            for doc in docs or []:
                dtoks = title_tokens(doc.get("title") or "")
                if not (ctoks and ctoks <= dtoks):
                    continue
                surnames = {primary_surname(a) for a in (doc.get("author_name") or [])}
                if surname not in surnames:
                    continue
                found.append(doc)
            return found

        matches = find_matches(obj.get("docs") if obj else [])
        if not matches:
            # Fallback keyword search: OL title+author search misses works
            # cataloged under a variant title (e.g. "Sams teach yourself
            # SQL in 10 minutes" for canonical "SQL in Ten Minutes").
            q_params = {"q": f"{title} {surname}", "limit": 10, "fields": fields}
            q_obj = fetcher.fetch_json(
                OL_SEARCH_URL + "?" + urllib.parse.urlencode(q_params))
            matches = find_matches(q_obj.get("docs") if q_obj else [])
        if matches:
            if matches:
                matches.sort(key=lambda d: int(d.get("edition_count") or 0), reverse=True)
                doc = matches[0]
                chosen_id = str(doc.get("key") or "").removeprefix("/works/")
                for isbn in valid_isbns(doc.get("isbn") or []):
                    if isbn not in used_isbns:
                        chosen_isbn = isbn
                        break
                reason = "verified via Open Library title+author search" if chosen_isbn else "work found, no checksum-valid ISBN in source response"
        if chosen_isbn:
            used_isbns.add(chosen_isbn)
            stats["canonical_isbn_verified"] += 1
        else:
            stats["canonical_isbn_unverified"] += 1
        source_id = chosen_id if chosen_id and chosen_id not in used_ids else f"CANON-{idx:02d}"
        used_ids.add(source_id)
        records.append({
            "title": title, "author": author, "category": category,
            "isbn13": chosen_isbn, "source": "canonical", "source_id": source_id,
        })
        outcomes.append({
            "index": idx, "title": title, "author": author,
            "legacy_category": legacy_category, "category": category,
            "isbn13": chosen_isbn, "source_id": source_id, "outcome": reason,
        })
    return records, outcomes


def finalize_pool(pool):
    """Filter, dedupe by work key, map categories. Returns (kept, stats)."""
    stats = Counter()
    canonical_keys = {work_key(t, a) for t, a, _ in CANONICAL_BOOKS}
    by_key = {}
    for cand in pool.values():
        if not cand["title"]:
            stats["excl_missing_title"] += 1
            continue
        if not cand["author"]:
            stats["excl_missing_author"] += 1
            continue
        if cand["source"] == "open_library" and not cand["languages"]:
            # Subjects-endpoint-only candidates carry no language
            # evidence; Decision 3 filters on stated language, so
            # evidence-free OL records do not enter the dataset.
            stats["excl_ol_no_language_evidence"] += 1
            continue
        if cand["source"] == "open_library" and cand["languages"] \
                and not set(cand["languages"]) & ALLOWED_OL_LANGUAGES:
            stats["excl_ol_language"] += 1
            continue
        if cand["source"] == "project_gutenberg":
            normed = [norm(s) for s in cand["subjects"]]
            if normed and all("periodicals" in n for n in normed):
                stats["excl_pg_periodical_only"] += 1
                continue
        key = work_key(cand["title"], cand["author"])
        if key in canonical_keys:
            stats["excl_canonical_duplicate"] += 1
            continue
        if key in by_key:
            stats["dedupe_work_key_dropped"] += 1
            keep = by_key[key]
            keep_score = (bool(keep["isbn_candidates"]), rank_score(keep)[1],
                          keep["source"] == "open_library")
            new_score = (bool(cand["isbn_candidates"]), rank_score(cand)[1],
                         cand["source"] == "open_library")
            if new_score > keep_score:
                merge_into(cand, keep)
                by_key[key] = cand
            else:
                merge_into(keep, cand)
            continue
        by_key[key] = cand
    kept = []
    for cand in by_key.values():
        category = map_category(cand)
        if category is None:
            stats["unmapped_excluded"] += 1
            continue
        cand = dict(cand)
        cand["category"] = category
        kept.append(cand)
    stats["mapped_pool"] = len(kept)
    return kept, stats


def selection_sort_key(cand):
    """Uniform key: ISBN-bearing first, then source rank desc, then id.

    Gutenberg records without an enriched download count fall back to
    authored/subject-rich ordering below every known-download rank
    (richness stored positive, negated here so richer sorts first).
    Tie-break is numeric Text# for Gutenberg, then source_id.
    """
    if cand["source"] == "open_library":
        primary = cand["edition_count"] * 1000 + cand["ratings_count"]
        secondary = 0
    elif cand["downloads"] is not None:
        primary, secondary = cand["downloads"], 0
    else:
        primary = -1
        secondary = (1000 if cand["author"] else 0) + len(cand["subjects"])
    has_isbn = 0 if cand["isbn_candidates"] else 1
    return (has_isbn, -primary, -secondary, cand["text_no"], cand["source_id"])


def select_records(kept, canonical_records, target_noncanonical):
    by_category = defaultdict(list)
    for cand in kept:
        by_category[cand["category"]].append(cand)
    for cat in by_category:
        by_category[cat].sort(key=selection_sort_key)
    canonical_counts = Counter(r["category"] for r in canonical_records)
    cap = int(MAX_SHARE * TARGET_TOTAL) - MIN_PER_CATEGORY  # merge headroom
    used_isbns = {r["isbn13"] for r in canonical_records if r["isbn13"]}
    used_ids = {r["source_id"].removeprefix("/works/") for r in canonical_records}
    selected = []
    anon_cap = int(ANON_CAP_SHARE * TARGET_TOTAL)
    anon_selected = 0
    chosen_counts = Counter(canonical_counts)
    # Round-robin on source rank, category by category in taxonomy order.
    pointers = Counter()
    active = [c for c in CATEGORIES if by_category.get(c)]
    exhausted = 0
    while len(selected) < target_noncanonical and exhausted < len(active):
        exhausted = 0
        for cat in active:
            if len(selected) >= target_noncanonical:
                break
            pool_list = by_category[cat]
            idx = pointers[cat]
            placed = False
            while idx < len(pool_list):
                cand = pool_list[idx]
                idx += 1
                if cand["source_id"] in used_ids:
                    continue
                if chosen_counts[cat] >= cap:
                    idx = len(pool_list)
                    break
                if cand["anonymous"] and anon_selected >= anon_cap:
                    continue
                isbn = next((x for x in cand["isbn_candidates"] if x not in used_isbns), None)
                if isbn:
                    used_isbns.add(isbn)
                used_ids.add(cand["source_id"])
                if cand["anonymous"]:
                    anon_selected += 1
                chosen_counts[cat] += 1
                selected.append({
                    "title": cand["title"], "author": cand["author"],
                    "category": cat, "isbn13": isbn,
                    "source": cand["source"], "source_id": cand["source_id"],
                })
                placed = True
                break
            pointers[cat] = idx
            if idx >= len(pool_list) or chosen_counts[cat] >= cap:
                exhausted += 1
    return selected, chosen_counts


def apply_merges(records, stats):
    merges = []
    merged_from = set()  # cycle guard: never merge the same category twice
    while True:
        counts = Counter(r["category"] for r in records)
        small = [c for c, n in sorted(counts.items()) if n < MIN_PER_CATEGORY
                 and MERGE_PARENT.get(c, c) != c and c not in merged_from]
        if not small:
            break
        cat = small[0]
        merged_from.add(cat)
        parent = MERGE_PARENT[cat]
        moved = 0
        for r in records:
            if r["category"] == cat:
                r["category"] = parent
                moved += 1
        merges.append({"from": cat, "to": parent, "records_remapped": moved,
                       "reason": f"verified {counts[cat]} books (<{MIN_PER_CATEGORY} minimum)"})
        stats["merges_applied"] += 1
    return merges


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cache-dir", default=str(REPO_ROOT / ".fetch-cache" / "responses"))
    parser.add_argument("--target", type=int, default=TARGET_TOTAL)
    parser.add_argument("--gutendex-pages", type=int, default=8,
                        help="popular pages per language for download enrichment (0=skip)")
    parser.add_argument("--smoke-categories", type=int, default=0,
                        help="if >0, only harvest the first N taxonomy categories and print coverage (no writes)")
    args = parser.parse_args()

    started = time.monotonic()
    started_at = datetime.now(timezone.utc)
    fetcher = Fetcher(args.cache_dir, gutendex_pages=args.gutendex_pages)
    stats = Counter()
    pool = {}
    categories = list(CATEGORIES)
    if args.smoke_categories:
        categories = categories[: args.smoke_categories]

    fields = "key,title,author_name,edition_count,isbn,subject,language,ratings_average,ratings_count,ddc,first_publish_year"
    for cat in categories:
        subjects_terms, keywords, _pg_terms = QUERIES[cat]
        for term in subjects_terms[:1]:
            for offset in (0, PAGE_SIZE):
                harvest_ol_search(fetcher, {
                    "subject": term, "limit": PAGE_SIZE, "offset": offset,
                    "fields": fields}, pool, stats)
        for phrase in keywords[:1]:
            harvest_ol_search(fetcher, {
                "q": phrase, "limit": PAGE_SIZE, "offset": 0,
                "sort": "editions", "fields": fields}, pool, stats)
        harvest_ol_subjects(fetcher, subjects_terms[0], 0, pool, stats)
        print(f"harvested {cat}: pool={len(pool)}", flush=True)

    for cat, phrase in EXTRA_KEYWORD_QUERIES:
        harvest_ol_search(fetcher, {
            "q": phrase, "limit": PAGE_SIZE, "offset": 0,
            "sort": "editions", "fields": fields}, pool, stats)

    harvest_gutenberg(fetcher, pool, stats)
    pg_yields = pg_query_yields(pool)
    if args.gutendex_pages > 0 and not args.smoke_categories:
        enrich_gutenberg_downloads(fetcher, pool, args.gutendex_pages, stats)

    if args.smoke_categories:
        canonical_records, canonical_outcomes = [], []
    else:
        canonical_records, canonical_outcomes = build_canonical(fetcher, stats)

    kept, pool_stats = finalize_pool(pool)
    # Booster rounds: categories still thin get deeper OL paging.
    for round_no in range(2):
        mapped_counts = Counter(c["category"] for c in kept)
        mapped_counts.update(r["category"] for r in canonical_records)
        thin = [c for c in categories if mapped_counts.get(c, 0) < 120]
        if not thin:
            break
        stats["booster_rounds"] += 1
        for cat in thin:
            subjects_terms, keywords, _ = QUERIES[cat]
            deep = (round_no + 1) * 2 * PAGE_SIZE  # deeper paging per round
            for term in subjects_terms[1:2]:
                for offset in (deep - 2 * PAGE_SIZE, deep - PAGE_SIZE):
                    harvest_ol_search(fetcher, {
                        "subject": term, "limit": PAGE_SIZE, "offset": offset,
                        "fields": fields}, pool, stats)
            for offset in (deep, deep + PAGE_SIZE):
                harvest_ol_search(fetcher, {
                    "subject": subjects_terms[0], "limit": PAGE_SIZE,
                    "offset": offset, "fields": fields}, pool, stats)
            harvest_ol_subjects(fetcher, subjects_terms[0],
                                (round_no + 1) * PAGE_SIZE, pool, stats)
            harvest_ol_search(fetcher, {
                "q": keywords[0], "limit": PAGE_SIZE, "offset": 0,
                "fields": fields}, pool, stats)
        kept, pool_stats = finalize_pool(pool)
        print(f"booster round {round_no + 1}: thin={thin} mapped={len(kept)}", flush=True)

    mapped_counts = Counter(c["category"] for c in kept)
    print("\ncoverage (mapped pool per category):")
    for cat in CATEGORIES:
        print(f"  {cat}: {mapped_counts.get(cat, 0)}")

    if args.smoke_categories:
        print("smoke mode: no files written")
        return 0

    target_noncanonical = args.target - len(canonical_records)
    selected, _counts = select_records(kept, canonical_records, target_noncanonical)
    records = [dict(r) for r in canonical_records] + selected
    merges = apply_merges(records, stats)
    total = len(records)
    final_counts = Counter(r["category"] for r in records)
    isbn_holders = sum(1 for r in records if r["isbn13"])
    anon_count = sum(1 for r in records if norm(r["author"]) == "anonymous")
    source_counts = Counter(r["source"] for r in records)

    manifest = {
        "mapping_version": MAPPING_VERSION,
        "retrieval_date": started_at.date().isoformat(),
        "retrieval_started_utc": started_at.isoformat(),
        "fetch_wall_seconds": round(time.monotonic() - started, 1),
        "fetch_stats": {**dict(stats), **dict(pool_stats)},
        "http_stats": dict(fetcher.stats),
        "sources_used": {
            "open_library": {
                "search": OL_SEARCH_URL + "?subject=<term>&limit=100&offset=<0|100|200|300|400|500>&fields=key,title,author_name,edition_count,isbn,subject,language,ratings_average,ratings_count,ddc,first_publish_year (also ?q=<phrase> with sort=editions or relevance; booster rounds page deeper)",
                "subjects": OL_SUBJECTS_URL + "?limit=100&offset=<0|100|200>",
                "canonical_lookup": OL_SEARCH_URL + "?title=<title>&author=<surname>&limit=10&fields=key,title,author_name,edition_count,isbn",
            },
            "project_gutenberg": {
                "bulk_catalog": PG_CATALOG_URL,
                "bulk_catalog_format": "pg_catalog.csv.gz: Text#,Type,Issued,Title,Language,Authors,Subjects,LoCC,Bookshelves (no download-count field in the current successor feed)",
                "download_enrichment": GUTENDEX_POPULAR_URL + " (bounded; failures tolerated)",
            },
        },
        "dead_paths_tried": sorted(set(fetcher.dead_paths)),
        "user_agent": USER_AGENT,
        "target_total": args.target,
        "actual_total": total,
        "floor_total": MIN_TOTAL_FLOOR,
        "mapped_pool_size": len(kept),
        "final_source_counts": dict(source_counts),
        "final_category_counts": dict(sorted(final_counts.items())),
        "final_category_count": len(final_counts),
        "real_isbn13_count": isbn_holders,
        "real_isbn13_share": round(isbn_holders / total, 4) if total else 0,
        "anonymous_count": anon_count,
        "anonymous_share": round(anon_count / total, 4) if total else 0,
        "canonical_isbn_outcomes": canonical_outcomes,
        "merges": merges,
        "per_category_query_terms": {
            cat: {"ol_subjects": QUERIES[cat][0], "ol_keywords": QUERIES[cat][1],
                  "pg_terms": QUERIES[cat][2]} for cat in CATEGORIES
        },
        "pg_query_yields": pg_yields,
        "extra_keyword_queries": EXTRA_KEYWORD_QUERIES,
        "selection": "round-robin by category (taxonomy order) on source rank: Open Library by valid-ISBN presence then edition_count/ratings; Gutenberg by download_count where enriched, else authored/subject-rich/Text# fallback; per-category cap 8% of target minus 25-book merge headroom",
        "dedupe": "normalized (title_key, primary_surname) across sources/editions/translations and against canonical 40; survivor prefers ISBN-bearing, then higher rank, then Open Library; source_id uniqueness enforced at selection",
        "drift_disclaimer": "Rerunning scripts/fetch_seed_books.py may legitimately drift: both source catalogs change daily, relevance/edition ordering shifts, and Gutendex enrichment is best-effort. The committed seed_books.jsonl and this manifest are the canonical record of this run.",
        "rederivation": "Every non-canonical record re-derives from its source_id: Open Library -> https://openlibrary.org/works/<source_id>, Gutenberg -> https://www.gutenberg.org/ebooks/<numeric id from GUT-<id>>. Canonical records carry their verified Open Library work key as source_id (CANON-<nn> only if no work matched). Bibliographic facts only were copied; no descriptions/covers/expressive metadata.",
    }

    # Validate the assembled dataset with the Decision 3 bounds
    # BEFORE writing either output file; on failure withhold the
    # dataset (and remove any stale one) so the committed pair can
    # never disagree. canonical=() because records[:40] ARE the
    # canonical books (exclusion is asserted by construction here
    # and independently in check.py).
    validation_errors = validate_seed_books(
        records, min_per_category=MIN_PER_CATEGORY, max_share=MAX_SHARE,
        min_categories=90, min_isbn_share=0.60)
    manifest["validation_errors"] = validation_errors
    if validation_errors or total < MIN_TOTAL_FLOOR:
        manifest["status"] = "withheld: dataset failed offline validation"
        (REPO_ROOT / "seed_books.provenance.json").write_text(
            json.dumps(manifest, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8")
        (REPO_ROOT / "seed_books.jsonl").unlink(missing_ok=True)
        print(f"BLOCKED: total={total} validation_errors={validation_errors[:5]}; "
              "manifest written, dataset withheld", file=sys.stderr)
        print("per-category yields:", dict(sorted(final_counts.items())), file=sys.stderr)
        return 2
    manifest["status"] = "ok"
    (REPO_ROOT / "seed_books.provenance.json").write_text(
        json.dumps(manifest, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    with (REPO_ROOT / "seed_books.jsonl").open("w", encoding="utf-8") as fh:
        for record in records:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")
    print(f"\nwrote {total} records ({len(final_counts)} categories, "
          f"ISBN share {isbn_holders / total:.1%}, anon {anon_count}), "
          f"merges={len(merges)}, wall={manifest['fetch_wall_seconds']}s")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
