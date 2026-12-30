"""Work out what a question is about: races, seasons, drivers and topic.

Plain rules, no LLM and no database. Names are matched exactly against the
aliases below. Nothing is guessed: an unknown name is simply not found.
"""
import re
import unicodedata
from dataclasses import dataclass, field

RACE_ALIASES = {
    "Abu Dhabi Grand Prix": ["abu dhabi", "yas marina"],
    "Australian Grand Prix": ["australian", "australia", "melbourne", "albert park"],
    "Austrian Grand Prix": ["austrian", "austria", "red bull ring", "spielberg"],
    "Azerbaijan Grand Prix": ["azerbaijan", "azerbaijani", "baku"],
    "Bahrain Grand Prix": ["bahrain", "sakhir"],
    "Belgian Grand Prix": ["belgian", "belgium", "spa", "spa francorchamps"],
    "British Grand Prix": ["british", "great britain", "silverstone", "uk"],
    "Canadian Grand Prix": ["canadian", "canada", "montreal"],
    "Chinese Grand Prix": ["chinese", "china", "shanghai"],
    "Dutch Grand Prix": ["dutch", "netherlands", "zandvoort"],
    "Emilia Romagna Grand Prix": ["emilia romagna", "imola"],
    "Hungarian Grand Prix": ["hungarian", "hungary", "hungaroring", "budapest"],
    "Italian Grand Prix": ["italian", "italy", "monza"],
    "Japanese Grand Prix": ["japanese", "japan", "suzuka"],
    "Las Vegas Grand Prix": ["las vegas", "vegas"],
    "Mexico City Grand Prix": ["mexico city", "mexico", "mexican"],
    "Miami Grand Prix": ["miami"],
    "Monaco Grand Prix": ["monaco", "monte carlo"],
    "Qatar Grand Prix": ["qatar", "lusail", "losail"],
    "Saudi Arabian Grand Prix": ["saudi arabian", "saudi arabia", "saudi", "jeddah"],
    "Singapore Grand Prix": ["singapore", "marina bay"],
    "Spanish Grand Prix": ["spanish", "spain", "barcelona", "catalunya"],
    "São Paulo Grand Prix": ["sao paulo", "brazilian", "brazil", "interlagos"],
    "United States Grand Prix": [
        "united states", "usa", "us grand prix", "us gp", "austin", "cota"],
}

DRIVER_NAMES = {
    "ALB": ["albon"], "ALO": ["alonso", "fernando"], "ANT": ["antonelli", "kimi"],
    "BEA": ["bearman"], "BOR": ["bortoleto"], "BOT": ["bottas", "valtteri"],
    "COL": ["colapinto"], "DEV": ["de vries"], "DOO": ["doohan"],
    "GAS": ["gasly"], "HAD": ["hadjar"], "HAM": ["hamilton", "lewis"],
    "HUL": ["hulkenberg"], "LAW": ["lawson"], "LEC": ["leclerc"],
    "MAG": ["magnussen"], "NOR": ["norris", "lando"], "OCO": ["ocon"],
    "PER": ["perez", "checo"], "PIA": ["piastri"], "RIC": ["ricciardo"],
    "RUS": ["russell"], "SAI": ["sainz"], "SAR": ["sargeant"],
    "STR": ["stroll"], "TSU": ["tsunoda", "yuki"],
    "VER": ["verstappen"], "ZHO": ["zhou", "guanyu"],
}

DRIVER_FULL_NAMES = {
    "ALB": "Alexander Albon", "ALO": "Fernando Alonso", "ANT": "Andrea Kimi Antonelli",
    "BEA": "Oliver Bearman", "BOR": "Gabriel Bortoleto", "BOT": "Valtteri Bottas",
    "COL": "Franco Colapinto", "DEV": "Nyck de Vries", "DOO": "Jack Doohan",
    "GAS": "Pierre Gasly", "HAD": "Isack Hadjar", "HAM": "Lewis Hamilton",
    "HUL": "Nico Hülkenberg", "LAW": "Liam Lawson", "LEC": "Charles Leclerc",
    "MAG": "Kevin Magnussen", "NOR": "Lando Norris", "OCO": "Esteban Ocon",
    "PER": "Sergio Pérez", "PIA": "Oscar Piastri", "RIC": "Daniel Ricciardo",
    "RUS": "George Russell", "SAI": "Carlos Sainz", "SAR": "Logan Sargeant",
    "STR": "Lance Stroll", "TSU": "Yuki Tsunoda", "VER": "Max Verstappen",
    "ZHO": "Zhou Guanyu",
}

# "the British driver" is about a person, not the British Grand Prix.
NOT_A_RACE = r"(?!\s+(?:drivers?|teams?|constructors?|rookies?|fans?|flags?)\b)"

TOPICS = (  # first match wins
    ("lap", r"laps? times?|fastest|quickest|(?:on|in|at|during) lap \d+|lap \d+"),
    ("strategy", r"strateg\w*|pit\w*|tires?|tyres?|stints?|compounds?|undercut"),
    ("race_result", r"won|wins?|winners?|victor\w*|podiums?|finish\w*|results?|points|"
                    r"retire\w*|dnf|grid|positions?|place[ds]?"),
    ("conditions", r"rain\w*|wet|dry|weather|temperatures?|safety cars?|vsc|red flags?"),
)
COMPARISON = r"compar\w*|versus|vs|differ\w*|faster than|better than"


@dataclass
class Scope:
    races: list = field(default_factory=list)
    seasons: list = field(default_factory=list)
    drivers: list = field(default_factory=list)
    laps: list = field(default_factory=list)
    topic: str = "general"
    comparison: bool = False

    @property
    def question_type(self):
        return "comparison" if self.comparison else self.topic


def normalise(text):
    """Lower case, no accents, hyphens as spaces."""
    text = unicodedata.normalize("NFKD", text)
    text = "".join(c for c in text if not unicodedata.combining(c))
    return re.sub(r"[-‐–—\s]+", " ", text).lower().strip()


def find(words, text, suffix=""):
    pattern = "|".join(re.escape(w) for w in sorted(words, key=len, reverse=True))
    return re.search(rf"\b(?:{pattern})\b{suffix}", text)


def parse_question(question):
    text = normalise(question)

    races = [race for race, aliases in RACE_ALIASES.items()
             if find(aliases, text, NOT_A_RACE)]
    seasons = sorted({int(y) for y in re.findall(r"\b(19[5-9]\d|20\d\d)\b", text)})

    # Codes count only in capitals, so "had" and "per" stay ordinary words.
    # In an all-capitals question codes are ambiguous, so only names count.
    shouting = question.isupper()
    drivers = [
        code for code, names in DRIVER_NAMES.items()
        if find(names, text) or (not shouting and re.search(rf"\b{code}\b", question))
    ]
    if "VER" not in drivers and re.search(r"\bMax\b", question):
        drivers.append("VER")

    topic = next((name for name, words in TOPICS
                  if re.search(rf"\b(?:{words})\b", text)), "general")
    return Scope(
        races=races, seasons=seasons, drivers=drivers,
        laps=[int(n) for n in re.findall(r"\blap (\d{1,2})\b", text)],
        topic=topic,
        comparison=len(drivers) >= 2 or bool(re.search(rf"\b(?:{COMPARISON})\b", text)),
    )


def scope_problem(scope, coverage):
    """Why the data cannot answer this, or None. coverage: {(season, race)}."""
    known = sorted({season for season, _ in coverage})
    span = f"{known[0]} to {known[-1]}" if known else "no seasons"

    outside = [s for s in scope.seasons if s not in known]
    if outside:
        return f"I only have data for {span}, not {', '.join(map(str, outside))}."
    for season in scope.seasons:
        for race in scope.races:
            if (season, race) not in coverage:
                return f"There is no {season} {race} in my data."
    if not (scope.races or scope.seasons or scope.drivers
            or scope.topic in ("race_result", "conditions")):
        return "I could not tell which race, season or driver you mean."
    return None
