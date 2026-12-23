-- Schéma relationnel, version 2 (SQLite). Dates : secondes Unix, UTC.
-- Les raisons de chaque choix sont dans decisions.md.
PRAGMA foreign_keys = ON;

-- 1. Ce qui passe à la radio -------------------------------------------------
CREATE TABLE stations (
  id    INTEGER PRIMARY KEY,
  name  TEXT NOT NULL UNIQUE CHECK (length(name) <= 100),
  code  TEXT NOT NULL UNIQUE CHECK (length(code) <= 100)  -- repère du fichier stations.json
  -- + adresses, logo et réglages de collecte
) STRICT;

CREATE TABLE artists (
  id        INTEGER PRIMARY KEY,
  name      TEXT NOT NULL CHECK (length(name) BETWEEN 1 AND 300),
  name_key  TEXT NOT NULL UNIQUE               -- nom simplifié : un artiste = une ligne
) STRICT;

CREATE TABLE tracks (
  id         INTEGER PRIMARY KEY,
  artist_id  INTEGER REFERENCES artists(id),   -- vide si la radio ne le donne pas
  title      TEXT NOT NULL CHECK (length(title) BETWEEN 1 AND 500),
  kind       TEXT NOT NULL DEFAULT 'music' CHECK (kind IN ('music', 'show', 'ad', 'jingle')),
  -- Valeurs déduites, tenues par la base : gardées pour la vitesse seulement.
  search_text TEXT NOT NULL DEFAULT '',        -- toutes les écritures simplifiées, à la suite
  plays      INTEGER NOT NULL DEFAULT 0 CHECK (plays >= 0),
  first_at   INTEGER,
  last_at    INTEGER
) STRICT;
CREATE INDEX tracks_by_popularity ON tracks (kind, plays, search_text);
CREATE INDEX tracks_by_last ON tracks (kind, last_at);
CREATE INDEX tracks_by_artist ON tracks (artist_id);

-- Chaque façon d'écrire un titre, une seule fois. Regrouper ou séparer deux titres
-- change track_id ici : aucun passage n'est réécrit, et rien n'est perdu.
CREATE TABLE spellings (
  id         INTEGER PRIMARY KEY,
  track_id   INTEGER NOT NULL REFERENCES tracks(id),
  artist     TEXT NOT NULL DEFAULT '' CHECK (length(artist) <= 300),
  title      TEXT NOT NULL CHECK (length(title) BETWEEN 1 AND 500),
  match_key  TEXT NOT NULL,                    -- artistes triés + titre sans « feat. »
  UNIQUE (artist, title)
) STRICT;
CREATE INDEX spellings_by_track ON spellings (track_id);
CREATE INDEX spellings_by_match ON spellings (match_key);

CREATE TABLE plays (
  id           INTEGER PRIMARY KEY,
  station_id   INTEGER NOT NULL REFERENCES stations(id),
  spelling_id  INTEGER NOT NULL REFERENCES spellings(id),
  started_at   INTEGER NOT NULL,
  last_seen    INTEGER NOT NULL CHECK (last_seen >= started_at)
) STRICT;
CREATE INDEX plays_by_date     ON plays (started_at, spelling_id, station_id);
CREATE INDEX plays_by_station  ON plays (station_id, started_at, spelling_id);
CREATE INDEX plays_by_spelling ON plays (spelling_id, started_at, station_id);

-- 2. Le compteur « +1 », tenu par la base --------------------------------------
CREATE TRIGGER plays_added AFTER INSERT ON plays BEGIN
  UPDATE tracks SET plays = plays + 1,
      first_at = min(coalesce(first_at, new.started_at), new.started_at),
      last_at = max(coalesce(last_at, new.started_at), new.started_at)
    WHERE id = (SELECT track_id FROM spellings WHERE id = new.spelling_id);
END;
CREATE TRIGGER plays_removed AFTER DELETE ON plays BEGIN
  UPDATE tracks SET plays = plays - 1,
      first_at = (SELECT min(p.started_at) FROM spellings s JOIN plays p ON p.spelling_id = s.id
                  WHERE s.track_id = tracks.id),
      last_at = (SELECT max(p.started_at) FROM spellings s JOIN plays p ON p.spelling_id = s.id
                 WHERE s.track_id = tracks.id)
    WHERE id = (SELECT track_id FROM spellings WHERE id = old.spelling_id);
END;
CREATE TRIGGER plays_corrected AFTER UPDATE OF spelling_id, started_at ON plays
WHEN old.spelling_id <> new.spelling_id OR old.started_at <> new.started_at BEGIN
  UPDATE tracks SET (plays, first_at, last_at) =
      (SELECT count(*), min(p.started_at), max(p.started_at)
       FROM spellings s JOIN plays p ON p.spelling_id = s.id WHERE s.track_id = tracks.id)
    WHERE id IN (SELECT track_id FROM spellings WHERE id IN (old.spelling_id, new.spelling_id));
END;
CREATE TRIGGER spellings_moved AFTER UPDATE OF track_id ON spellings
WHEN old.track_id <> new.track_id BEGIN
  UPDATE tracks SET (plays, first_at, last_at) =
      (SELECT count(*), min(p.started_at), max(p.started_at)
       FROM spellings s JOIN plays p ON p.spelling_id = s.id WHERE s.track_id = tracks.id)
    WHERE id IN (old.track_id, new.track_id);
END;

-- 3. Fiches des titres -----------------------------------------------------------
CREATE TABLE genres (
  id    INTEGER PRIMARY KEY,
  name  TEXT NOT NULL UNIQUE CHECK (length(name) <= 100)
) STRICT;

CREATE TABLE track_details (
  track_id      INTEGER PRIMARY KEY REFERENCES tracks(id) ON DELETE CASCADE,
  genre_id      INTEGER REFERENCES genres(id),
  album         TEXT CHECK (length(album) <= 500),
  duration      INTEGER CHECK (duration > 0),   -- secondes
  release_date  TEXT CHECK (length(release_date) <= 10),
  isrc          TEXT CHECK (length(isrc) = 12),
  cover_url     TEXT,
  preview_url   TEXT,
  lyrics        TEXT,
  manual        INTEGER NOT NULL DEFAULT 0 CHECK (manual IN (0, 1))
) STRICT;
CREATE INDEX track_details_by_genre ON track_details (genre_id);
CREATE INDEX track_details_by_isrc ON track_details (isrc);

-- Le numéro du titre chez Deezer, iTunes, YouTube... Deux titres avec le même numéro
-- sont proposés au regroupement ; l'administrateur décide.
CREATE TABLE external_ids (
  track_id     INTEGER NOT NULL REFERENCES tracks(id) ON DELETE CASCADE,
  service      TEXT NOT NULL CHECK (service IN ('deezer', 'itunes', 'spotify', 'youtube')),
  external_id  TEXT NOT NULL CHECK (length(external_id) <= 100),
  PRIMARY KEY (track_id, service)
) STRICT, WITHOUT ROWID;
CREATE INDEX external_ids_by_id ON external_ids (service, external_id);

-- 4. Travail en attente ------------------------------------------------------------
-- Une seule file au lieu d'états répartis dans trois tables.
CREATE TABLE jobs (
  track_id   INTEGER NOT NULL REFERENCES tracks(id) ON DELETE CASCADE,
  task       TEXT NOT NULL CHECK (task IN ('details', 'lyrics', 'video', 'cover')),
  status     TEXT NOT NULL DEFAULT 'pending'
             CHECK (status IN ('pending', 'done', 'not_found', 'ambiguous', 'error')),
  retry_at   INTEGER,
  PRIMARY KEY (track_id, task)
) STRICT, WITHOUT ROWID;
CREATE INDEX jobs_to_do ON jobs (task, retry_at) WHERE status IN ('pending', 'error');

-- Propositions à départager : supprimées une fois le choix fait.
CREATE TABLE candidates (
  id        INTEGER PRIMARY KEY,
  track_id  INTEGER NOT NULL,
  task      TEXT NOT NULL,
  data      BLOB NOT NULL,                      -- réponse du service, JSON compressé
  FOREIGN KEY (track_id, task) REFERENCES jobs (track_id, task) ON DELETE CASCADE
) STRICT;
CREATE INDEX candidates_by_job ON candidates (track_id, task);
