from dataclasses import dataclass, field

# Every competition ESPN publishes is ingested (about 220: /apis/site/v2/leagues/dropdown?sport=soccer)
# and every football match Polymarket lists in the window is priced when it can be paired with an ESPN
# fixture. Nothing needs listing here; these labels only shorten the names of the big competitions.
SHORT_LABELS = {
    "eng.1": "Premier League", "eng.2": "Championship", "eng.3": "League One", "eng.4": "League Two", "eng.5": "National League",
    "esp.1": "La Liga", "ita.1": "Serie A", "ger.1": "Bundesliga", "fra.1": "Ligue 1", "ned.1": "Eredivisie", "por.1": "Primeira Liga",
    "tur.1": "Super Lig", "usa.1": "MLS", "mex.1": "Liga MX", "bra.1": "Brasileirao", "arg.1": "Liga Profesional (Argentina)",
    "uefa.champions": "Champions League", "uefa.europa": "Europa League", "uefa.europa.conf": "Conference League",
    "eng.fa": "FA Cup", "eng.league_cup": "Carabao Cup", "esp.copa_del_rey": "Copa del Rey", "ita.coppa_italia": "Coppa Italia",
    "ger.dfb_pokal": "DFB-Pokal", "fra.coupe_de_france": "Coupe de France", "conmebol.libertadores": "Copa Libertadores",
    "conmebol.sudamericana": "Copa Sudamericana", "fifa.world": "World Cup", "uefa.euro": "Euros", "uefa.nations": "Nations League",
    "caf.nations": "Africa Cup of Nations", "conmebol.america": "Copa America", "fifa.cwc": "Club World Cup",
}
# The competitions most people look for first. They are listed at the top of the Matches tab with their next
# fixture, sorted first in every list, and offered as one "Top leagues" filter. Everything else is still covered.
TOP_LEAGUES = ["eng.1", "esp.1", "ita.1", "ger.1", "fra.1", "uefa.champions", "uefa.europa", "uefa.europa.conf",
               "ned.1", "por.1", "tur.1", "bel.1", "sco.1", "eng.2", "ksa.1", "usa.1", "mex.1", "bra.1", "arg.1",
               "eng.fa", "eng.league_cup", "esp.copa_del_rey", "ita.coppa_italia", "ger.dfb_pokal", "fra.coupe_de_france",
               "conmebol.libertadores", "conmebol.sudamericana", "fifa.world", "uefa.euro", "uefa.nations", "caf.nations",
               "conmebol.america", "fifa.cwc"]
POLYMARKET_SOCCER_TAG = "100350"


@dataclass
class ModelConfig:
    league_gpg: float = 1.40            # goals per team per match; refreshed per league from data
    home_factor: float = 1.10           # multiplicative on home goals (and 1/x on away); refreshed per league
    dc_rho: float = -0.08               # Dixon-Coles low-score correction (more 0-0 / 1-1 than plain Poisson)
    shrink_games: float = 6.0           # pull ratings toward league average
    half_life: float = 14.0             # recency half-life in matches
    # The NBA record showed model "edges" over the market were not real, so the football
    # model is anchored to the market from day one: final = w*model + (1-w)*market,
    # w = min(anchor_cap, n/(n+anchor_games)). Raise the cap only when graded picks earn it.
    anchor_cap: float = 0.35
    anchor_games: float = 10.0
    anchor_min_liquidity: float = 3000.0  # Polymarket 1X2 must be this liquid to be the anchor (else the sportsbook line ESPN carries)


@dataclass
class SimConfig:
    runs: int = 10000
    form_games: int = 10                # the simulation looks at each side's last 10 matches...
    recent_games: int = 5               # ...and counts the last 5 double
    form_shrink: float = 3.0            # pseudo-matches at league average
    missing_weight: float = 0.6         # share of a missing player's goal involvement the team does not replace
    max_squad_cut: float = 0.25


@dataclass
class BettingConfig:
    bankroll: float = 500.0
    edge_threshold: float = 0.04
    prob_floor: float = 0.30            # football sides are rarely > 55%; draws and away wins are legitimate picks
    min_liquidity: float = 1000.0
    kelly_fraction: float = 0.25
    max_stake_pct: float = 0.02
    max_picks_per_game: int = 2
    max_picks_per_day: int = 8
    prop_min_games: int = 5
    qualify_prob: float = 0.65


@dataclass
class Settings:
    model: ModelConfig = field(default_factory=ModelConfig)
    sim: SimConfig = field(default_factory=SimConfig)
    betting: BettingConfig = field(default_factory=BettingConfig)
    db_path: str = "data/soccer_analyst.sqlite"
    lookback_days: int = 240            # results kept for ratings (covers Aug-May and calendar-year leagues alike)
    lookahead_days: int = 14            # fixtures shown and simulated (long enough to span the winter break)
    market_days: int = 4                # Polymarket window (its feed is heavy: about 10 MB a page)
    recheck_days: int = 2               # past days re-fetched every run (late results, corrections)
    max_days_per_run: int = 90          # back-fill day-requests per run; one request covers every league
    max_rosters_per_run: int = 120
    roster_max_age_hours: float = 20.0
    lineup_games: int = 10              # line-ups are fetched for each upcoming side's last 10 matches
    standard_lines: dict = field(default_factory=lambda: {
        "g": [0.5, 1.5], "a": [0.5], "sh": [0.5, 1.5, 2.5, 3.5], "sot": [0.5, 1.5, 2.5]})


SETTINGS = Settings()
