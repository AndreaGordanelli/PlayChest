"""Schema of the games table shipped to the browser.

Shared by the BGG indexer and the library merger so both write the same
columns. The frontend selects columns by name, so adding columns is safe.
"""

GAME_COLUMNS = [
    "id", "name", "description", "categories", "mechanics", "players",
    "weight", "playing_time", "min_age", "rank", "usersrated", "numowned",
    "rating", "numplays", "image", "tags", "collection_owners",
    "previous_players", "expansions", "color", "is_expansion", "parent_ids",
]

CREATE_GAMES_TABLE = '''
    CREATE TABLE games (
        id INTEGER PRIMARY KEY,
        name TEXT NOT NULL,
        description TEXT,
        categories TEXT,         -- JSON array
        mechanics TEXT,          -- JSON array
        players TEXT,            -- JSON array of [number, type] pairs
        weight REAL,
        playing_time TEXT,
        min_age INTEGER,
        rank INTEGER,
        usersrated INTEGER,
        numowned INTEGER,
        rating REAL,
        numplays INTEGER,
        image TEXT,
        tags TEXT,               -- JSON array of BGG collection status flags
        collection_owners TEXT,  -- JSON array of BGG usernames
        previous_players TEXT,   -- JSON array
        expansions TEXT,         -- JSON array of {id, name, players, image}
        color TEXT,              -- "r, g, b" extracted from the cover
        is_expansion INTEGER,    -- 1 for expansions kept as hidden rows
        parent_ids TEXT          -- JSON array of base game ids (expansion rows)
    )
'''

CREATE_GAMES_INDEXES = [
    'CREATE INDEX idx_name ON games(name)',
    'CREATE INDEX idx_categories ON games(categories)',
    'CREATE INDEX idx_mechanics ON games(mechanics)',
    'CREATE INDEX idx_weight ON games(weight)',
    'CREATE INDEX idx_playing_time ON games(playing_time)',
    'CREATE INDEX idx_min_age ON games(min_age)',
    'CREATE INDEX idx_rank ON games(rank)',
    'CREATE INDEX idx_rating ON games(rating)',
    'CREATE INDEX idx_numplays ON games(numplays)',
]


def create_games_table(cursor):
    cursor.execute('DROP TABLE IF EXISTS games')
    cursor.execute(CREATE_GAMES_TABLE)
    for statement in CREATE_GAMES_INDEXES:
        cursor.execute(statement)
