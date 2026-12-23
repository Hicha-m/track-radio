-- Schéma relationnel proposé (SQLite). Dates : secondes Unix, UTC.
PRAGMA foreign_keys = ON;

-- 1. Ce qui passe à la radio -------------------------------------------------
CREATE TABLE stations (
  id    INTEGER PRIMARY KEY,
  name  TEXT NOT NULL UNIQUE,
  slug  TEXT NOT NULL UNIQUE
  -- + adresses et réglages de collecte, inchangés
) STRICT;

CREATE TABLE artists (
  id      INTEGER PRIMARY KEY,
  name    TEXT NOT NULL,
  search  TEXT NOT NULL UNIQUE          -- sans accents ni majuscules
) STRICT;

CREATE TABLE tracks (
  id         INTEGER PRIMARY KEY,
  artist_id  INTEGER REFERENCES artists(id),  -- vide si la radio ne le donne pas
  title      TEXT NOT NULL,
  search     TEXT NOT NULL,
  public_id  BLOB NOT NULL UNIQUE CHECK (length(public_id) = 32),  -- identifiant actuel des liens
  hidden     INTEGER NOT NULL DEFAULT 0 CHECK (hidden IN (0, 1))
) STRICT;
CREATE UNIQUE INDEX tracks_identity ON tracks (coalesce(artist_id, 0), search);

CREATE TABLE plays (
  id          INTEGER PRIMARY KEY,
  station_id  INTEGER NOT NULL REFERENCES stations(id) ON DELETE CASCADE,
  track_id    INTEGER NOT NULL REFERENCES tracks(id),
  started_at  INTEGER NOT NULL,
  last_seen   INTEGER NOT NULL,
  source      TEXT NOT NULL,
  CHECK (last_seen >= started_at)
) STRICT;
CREATE INDEX plays_by_station ON plays (station_id, started_at, track_id);
CREATE INDEX plays_by_track   ON plays (track_id, started_at, station_id);
CREATE INDEX plays_by_date    ON plays (started_at, track_id, station_id);

-- Texte reçu et orthographe d'origine : gardés, lus seulement pour vérifier.
CREATE TABLE play_sources (
  play_id  INTEGER PRIMARY KEY REFERENCES plays(id) ON DELETE CASCADE,
  artist   TEXT,
  title    TEXT NOT NULL,
  raw      TEXT NOT NULL
) STRICT;

-- 2. Totaux de tout l'historique, tenus à jour par la base elle-même ----------
-- Pas de totaux par jour : compter les passages d'une période est plus rapide (mesuré).
CREATE TABLE track_totals (
  track_id  INTEGER PRIMARY KEY REFERENCES tracks(id),
  plays     INTEGER NOT NULL CHECK (plays >= 0),
  first_at  INTEGER,
  last_at   INTEGER
) STRICT;
CREATE INDEX track_totals_by_plays ON track_totals (plays);
CREATE INDEX track_totals_by_last  ON track_totals (last_at);

CREATE TRIGGER plays_added AFTER INSERT ON plays BEGIN
  INSERT INTO track_totals VALUES (new.track_id, 1, new.started_at, new.started_at)
    ON CONFLICT DO UPDATE SET plays = plays + 1,
      first_at = min(coalesce(first_at, excluded.first_at), excluded.first_at),
      last_at = max(coalesce(last_at, excluded.last_at), excluded.last_at);
END;
CREATE TRIGGER plays_removed AFTER DELETE ON plays BEGIN
  UPDATE track_totals SET plays = plays - 1,
      first_at = (SELECT min(started_at) FROM plays WHERE track_id = old.track_id),
      last_at = (SELECT max(started_at) FROM plays WHERE track_id = old.track_id)
    WHERE track_id = old.track_id;
  DELETE FROM track_totals WHERE track_id = old.track_id AND plays = 0;
END;
-- Une correction de radio, de titre ou d'heure = retirer puis ajouter.
CREATE TRIGGER plays_moved AFTER UPDATE OF station_id, track_id, started_at ON plays
WHEN old.station_id <> new.station_id OR old.track_id <> new.track_id
  OR old.started_at <> new.started_at
BEGIN
  UPDATE track_totals SET plays = plays - 1 WHERE track_id = old.track_id;
  INSERT INTO track_totals VALUES (new.track_id, 1, new.started_at, new.started_at)
    ON CONFLICT DO UPDATE SET plays = plays + 1;
  DELETE FROM track_totals WHERE track_id = old.track_id AND plays = 0;
  UPDATE track_totals SET
      first_at = (SELECT min(started_at) FROM plays WHERE track_id = track_totals.track_id),
      last_at = (SELECT max(started_at) FROM plays WHERE track_id = track_totals.track_id)
    WHERE track_id IN (old.track_id, new.track_id);
END;

-- 3. Fiches des titres ---------------------------------------------------------
CREATE TABLE genres (
  id    INTEGER PRIMARY KEY,
  name  TEXT NOT NULL UNIQUE
) STRICT;

CREATE TABLE track_details (
  track_id      INTEGER PRIMARY KEY REFERENCES tracks(id) ON DELETE CASCADE,
  status        TEXT NOT NULL DEFAULT 'pending',
  manual        INTEGER NOT NULL DEFAULT 0 CHECK (manual IN (0, 1)),
  provider      TEXT,
  provider_id   TEXT,
  album         TEXT,
  duration      INTEGER,
  isrc          TEXT,
  genre_id      INTEGER REFERENCES genres(id),
  cover_url     TEXT,
  preview_url   TEXT,
  checked_at    INTEGER,
  retry_at      INTEGER,
  extra         TEXT CHECK (extra IS NULL OR json_valid(extra))  -- champs rares
) STRICT;
CREATE INDEX track_details_to_do ON track_details (retry_at) WHERE status = 'pending';
CREATE INDEX track_details_by_genre ON track_details (genre_id);

CREATE TABLE track_lyrics (
  track_id  INTEGER PRIMARY KEY REFERENCES tracks(id) ON DELETE CASCADE,
  status    TEXT NOT NULL DEFAULT 'pending',
  body      TEXT
) STRICT;

-- Propositions des catalogues (Deezer, iTunes, YouTube...), lues par l'administration.
CREATE TABLE track_candidates (
  id           INTEGER PRIMARY KEY,
  track_id     INTEGER NOT NULL REFERENCES tracks(id) ON DELETE CASCADE,
  kind         TEXT NOT NULL CHECK (kind IN ('recording', 'lyrics', 'video')),
  provider     TEXT NOT NULL,
  provider_id  TEXT NOT NULL,
  data         BLOB NOT NULL,                              -- JSON compressé
  UNIQUE (track_id, kind, provider, provider_id)
) STRICT;

-- 4. Liste noire ---------------------------------------------------------------
-- La règle est gardée ; tracks.hidden en est la conséquence, lue par toutes les pages.
CREATE TABLE hidden_rules (
  id      INTEGER PRIMARY KEY,
  artist  TEXT,
  title   TEXT NOT NULL,
  UNIQUE (artist, title)
) STRICT;
