from dataclasses import dataclass, field

# ESPN league code -> label and Polymarket series id (gamma-api /sports, verified 2026-12-24).
# Adding a competition is one line here; ESPN lists codes at /apis/site/v2/sports/soccer/<code>/scoreboard.
LEAGUES = {
    "eng.1": {"label": "Premier League", "pm_series": "10188"},
    "esp.1": {"label": "La Liga", "pm_series": "10193"},
    "ita.1": {"label": "Serie A", "pm_series": "10203"},
    "ger.1": {"label": "Bundesliga", "pm_series": "10194"},
    "fra.1": {"label": "Ligue 1", "pm_series": "10195"},
    "uefa.champions": {"label": "Champions League", "pm_series": "10204"},
    "uefa.europa": {"label": "Europa League", "pm_series": "10209"},
}


@dataclass
class ModelConfig:
    league_gpg: float = 1.40            # goals per team per match; refreshed from data
    home_factor: float = 1.12           # multiplicative on home goals (and 1/x on away); refreshed from data
    dc_rho: float = -0.08               # Dixon-Coles low-score correction (more 0-0 / 1-1 than plain Poisson)
    shrink_games: float = 6.0           # pull ratings toward league average
    half_life: float = 14.0             # recency half-life in matches
    # The NBA record showed model "edges" over the market were not real, so the football
    # model is anchored to the market from day one: final = w*model + (1-w)*market,
    # w = min(anchor_cap, n/(n+anchor_games)). Raise the cap only when graded picks earn it.
    anchor_cap: float = 0.35
    anchor_games: float = 10.0
    anchor_min_liquidity: float = 5000.0  # Polymarket 1X2 must be this liquid to be the anchor (else DraftKings via ESPN)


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
    betting: BettingConfig = field(default_factory=BettingConfig)
    db_path: str = "data/soccer_analyst.sqlite"
    season_start_month: int = 8         # seasons run Aug -> May
    lookahead_days: int = 4
    recheck_days: int = 2               # past days re-fetched every run (late results, corrections)
    max_days_per_run: int = 450         # scoreboard day-requests per run while back-filling the season
    standard_lines: dict = field(default_factory=lambda: {
        "g": [0.5, 1.5], "a": [0.5], "sh": [0.5, 1.5, 2.5, 3.5], "sot": [0.5, 1.5, 2.5]})


SETTINGS = Settings()
