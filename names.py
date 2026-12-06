"""Identité des joueurs malgré les variantes d'orthographe des feuilles de match.

Une même personne peut apparaître sous plusieurs noms d'une feuille à l'autre :
- accents ou casse : « Loïs » / « Lois », « von Burg » / « Von Burg » ;
- prénoms en plus ou en moins : « Musolino Nicolas » / « Musolino Nicolas William ».

Deux noms d'une même équipe désignent le même joueur quand leurs mots (sans accents ni casse)
sont identiques, ou quand ceux du nom court, au moins deux, figurent tous dans le nom long.
Garde-fou : deux fiches présentes sur une même feuille de match sont deux joueurs distincts.
"""
import re
import unicodedata
from collections import defaultdict


def tokens(name):
    s = unicodedata.normalize("NFKD", name or "")
    s = "".join(c for c in s if not unicodedata.combining(c)).lower()
    return frozenset(t for t in re.split(r"[^a-z]+", s) if t)


def same_player(a, b):
    ta, tb = tokens(a), tokens(b)
    if not ta or not tb:
        return False
    if ta == tb:
        return True
    short, long_ = (ta, tb) if len(ta) <= len(tb) else (tb, ta)
    return len(short) >= 2 and short < long_


def _rank(name):
    """Nom affiché : le plus complet (plus de prénoms), puis celui qui garde ses accents."""
    return (len(tokens(name)), sum(not c.isascii() for c in name), len(name))


def best_name(a, b):
    return b if _rank(b) > _rank(a) else a


def find_player(con, team_id, name, exclude=()):
    """player_id existant pour ce nom dans l'équipe (None si aucun ou ambigu).
    exclude : joueurs déjà présents sur la feuille en cours d'import."""
    rows = [r for r in con.execute("SELECT player_id, name FROM players WHERE team_id=?", (team_id,))
            if r["player_id"] not in exclude and same_player(r["name"], name)]
    exact = [r for r in rows if tokens(r["name"]) == tokens(name)]
    hits = exact or rows
    return hits[0]["player_id"] if len(hits) == 1 else None


def rename(con, player_id, name):
    """Adopte `name` comme nom affiché s'il est plus complet que le nom actuel."""
    cur = con.execute("SELECT name FROM players WHERE player_id=?", (player_id,)).fetchone()["name"]
    if best_name(cur, name) != cur:
        con.execute("UPDATE players SET name=? WHERE player_id=?", (name, player_id))


PROFILE_COLS = ["position", "position_src", "nat_code", "nationality", "height", "birth_year", "photo"]


def merge_duplicates(con):
    """Fusionne les fiches en double d'une même équipe. Renvoie [(nom gardé, nom fusionné), …]."""
    games = defaultdict(set)
    for r in con.execute("SELECT player_id, game_id FROM player_game"):
        games[r["player_id"]].add(r["game_id"])
    merged = []
    for (team_id,) in con.execute("SELECT DISTINCT team_id FROM players").fetchall():
        rows = con.execute("SELECT * FROM players WHERE team_id=?", (team_id,)).fetchall()
        # Le nom le plus complet d'abord, puis le joueur aux plus nombreux matchs
        rows = sorted(rows, key=lambda r: (_rank(r["name"]), len(games[r["player_id"]])), reverse=True)
        kept = []   # [player_id, nom, matchs]
        for r in rows:
            pid, name = r["player_id"], r["name"]
            targets = [k for k in kept if same_player(k[1], name) and not (k[2] & games[pid])]
            exact = [k for k in targets if tokens(k[1]) == tokens(name)]
            targets = exact or targets
            target = targets[0] if len(targets) == 1 else None   # ambigu : on ne fusionne pas
            if target is None:
                kept.append([pid, name, set(games[pid])])
                continue
            keep = target[0]
            con.execute("UPDATE player_game SET player_id=? WHERE player_id=?", (keep, pid))
            for col in PROFILE_COLS:
                con.execute(f"UPDATE players SET {col}=? WHERE player_id=? AND {col} IS NULL", (r[col], keep))
            con.execute("DELETE FROM players WHERE player_id=?", (pid,))
            target[2] |= games[pid]
            merged.append((target[1], name))
    return merged
