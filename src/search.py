"""Shared title matching. Keep provider IDs and original display titles intact."""
import re
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from functools import wraps

_AR = str.maketrans("أإآٱى", "ااااي")


def normalize(text):
    text = unicodedata.normalize("NFKD", text or "").casefold().translate(_AR)
    text = "".join(c for c in text if not unicodedata.combining(c) and c != "ـ")
    return " ".join(re.findall(r"[^\W_]+", text))


_GROUPS = [
    ("naruto", "ناروتو"),
    ("naruto shippuden", "naruto shippuuden", "ناروتو شيبودن"),
    ("one piece", "ون بيس", "وان بيس"),
    ("death note", "مذكرة الموت", "ديث نوت"),
    ("attack on titan", "هجوم العمالقة", "shingeki no kyojin"),
    ("demon slayer", "قاتل الشياطين", "kimetsu no yaiba"),
    ("spongebob squarepants", "سبونج بوب", "spongebob"),
    ("tom and jerry", "توم وجيري", "توم و جيري"),
    ("detective conan", "المحقق كونان", "meitantei conan"),
]
ALIASES = {normalize(name): group for group in _GROUPS for name in group}


def variants(query):
    key = normalize(query)
    return {normalize(s) for s in ALIASES.get(key, (key,))}


def arabic_title(title, supplied):
    """Use the curated translation for known exact titles with conflicting metadata."""
    group = ALIASES.get(normalize(title))
    if group:
        return next((name for name in group if re.search(r"[\u0600-\u06ff]", name)), supplied)
    return supplied


def score(query, anime):
    names = [anime.title_en, anime.title_romaji, anime.title_jp, anime.title_ar,
             *(anime.other_names or [])]
    best = 0
    candidates = variants(query)
    for i, name in enumerate(names):
        title = normalize(name)
        if not title:
            continue
        for q in candidates:
            if not q:
                continue
            if title == q:
                # Alternate metadata can be noisy. Prefer the primary title.
                best = max(best, 100 if i == 0 else 96)
            elif title.startswith(q + " "):
                best = max(best, 90)
            elif f" {q} " in f" {title} ":
                best = max(best, 80)
            elif set(q.split()).issubset(title.split()):
                best = max(best, 70)
            elif len(q) >= 3 and " " not in q and q in title:
                best = max(best, 60)
    return best


def ranked(query, results):
    seen = set()
    output = []
    for points, item in sorted(((score(query, r), r) for r in results),
                               key=lambda pair: -pair[0]):
        key = (item.type, item.id)
        if key not in seen and (points >= 60 or len(normalize(query)) == 1):
            seen.add(key)
            output.append(item)
    return output


def relevant(fn):
    @wraps(fn)
    def search(self, query):
        if not normalize(query):
            return []
        found = ranked(query, fn(self, query.strip()) or [])
        aliases = ALIASES.get(normalize(query))
        if not found and aliases and aliases[0] != normalize(query):
            found = ranked(query, fn(self, aliases[0]) or [])
        return found
    return search


def resolve(query, hits):
    exact = [a for a in hits if score(query, a) == 100]
    return exact[0] if len(exact) == 1 else None


def search_all(query, manager):
    """Search concurrently, keeping provider-specific IDs separate."""
    def lookup(meta):
        try:
            provider = manager.get_provider(meta["id"])
            results = provider.search_anime(query) or []
            error = getattr(getattr(provider, "api", provider), "search_error", None)
            if not results and isinstance(error, str) and error:
                return [], (meta["id"], error)
            return [(score(query, a), meta["id"], a) for a in results], None
        except Exception as exc:
            return [], (meta["id"], type(exc).__name__)

    with ThreadPoolExecutor(max_workers=6) as pool:
        batches = list(pool.map(lookup, manager.list_providers()))
    hits = [item for batch, _ in batches for item in batch]
    return sorted(hits, key=lambda item: -item[0]), [e for _, e in batches if e]
