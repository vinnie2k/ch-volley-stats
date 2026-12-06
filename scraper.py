"""Récupère les matchs de LNA Hommes sur volleyball.ch, télécharge les feuilles de
statistiques officielles (PDF) et les importe dans la base SQLite.

Usage :  python scraper.py [--season 2026] [--league 7088] [--reparse]
"""
import argparse
import json
import re
import sys
import time
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path

import db
import names
import parse_stats
import positions

BASE = "https://www.volleyball.ch"
PDF_DIR = Path(__file__).parent / "data" / "pdf"
UA = "Mozilla/5.0 (ch-volley-stats; consultation statistiques LNA)"
# Identifiant de la « server action » Next.js qui renvoie la liste des matchs.
# Il change quand le site est redéployé : on le redécouvre alors automatiquement.
GAMES_ACTION = "4f4a04331e8b7f7726ca7b74caf8b2e1358570d4"
ACTION_CACHE = Path(__file__).parent / "data" / "action_id.txt"
# Noms mal saisis dans les PDF sources eux-mêmes : caractère perdu (le « ñ » devient « ? »),
# prénom placé avant le nom (feuille du match 401108)
NAME_FIXES = {"Urue?a Daniel": "Urueña Daniel",
              "William Musolino Nicolas": "Musolino Nicolas William"}


def http(url, data=None, headers=None):
    req = urllib.request.Request(url, data=data, headers={"User-Agent": UA, **(headers or {})})
    with urllib.request.urlopen(req, timeout=60) as r:
        return r.read()


def call_action(action_id, args, route="/fr/game-center"):
    body = http(BASE + route, json.dumps(args).encode(), {
        "Accept": "text/x-component",
        "Next-Action": action_id,
        "Content-Type": "text/plain;charset=UTF-8",
    }).decode("utf-8")
    # Réponse RSC : lignes « 0:... », « 1:<json> »
    for line in body.splitlines():
        if line.startswith("1:"):
            return json.loads(line[2:])
    return None


def _looks_like_games(res):
    return isinstance(res, list) and (not res or "gameId" in res[0])


def fetch_games(season, league):
    args = [f"?leagueId={league}&includeCup=0&dateStart={season}-05-21&dateEnd={season + 1}-05-20"]
    candidates = [ACTION_CACHE.read_text().strip()] if ACTION_CACHE.exists() else []
    candidates.append(GAMES_ACTION)
    for aid in candidates:
        try:
            res = call_action(aid, args)
            if _looks_like_games(res):
                return res
        except Exception:
            pass
    # Redécouverte : on essaie chaque identifiant d'action présent dans les scripts du site
    print("Identifiant d'action périmé, recherche dans les scripts du site…")
    html = http(BASE + "/fr/game-center").decode("utf-8", "replace")
    for chunk in sorted(set(re.findall(r'/_next/static/chunks/[^"]+\.js', html))):
        js = http(BASE + chunk).decode("utf-8", "replace")
        for aid in dict.fromkeys(re.findall(r'\("([0-9a-f]{40})"\)', js)):
            try:
                res = call_action(aid, args)
            except Exception:
                continue
            if res and _looks_like_games(res):
                ACTION_CACHE.parent.mkdir(parents=True, exist_ok=True)
                ACTION_CACHE.write_text(aid)
                return res
    raise RuntimeError("Impossible de récupérer la liste des matchs")


def upsert_game(con, g, season, league):
    for side in ("home", "away"):
        t = g["teams"][side]
        con.execute("INSERT INTO teams(team_id, name, club_id, logo) VALUES (?,?,?,?) "
                    "ON CONFLICT(team_id) DO UPDATE SET name=excluded.name, logo=excluded.logo",
                    (t["teamId"], t["caption"], t["clubId"], t["logo"]))
    rs = g.get("resultSummary") or {}
    sets = [[s["home"], s["away"]] for s in g.get("setResults") or []]
    refs = ", ".join(f'{r["firstName"]} {r["lastName"]}' for k, r in sorted((g.get("referees") or {}).items())
                     if k in ("1", "2") and r)
    hall = g.get("hall") or {}
    con.execute("""
        INSERT INTO games(game_id, season, league_id, phase, group_name, play_date, home_team_id, away_team_id,
                          home_sets, away_sets, set_results, hall, city, referees)
        VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        ON CONFLICT(game_id) DO UPDATE SET play_date=excluded.play_date, home_sets=excluded.home_sets,
            away_sets=excluded.away_sets, set_results=excluded.set_results, hall=excluded.hall,
            city=excluded.city, referees=excluded.referees, phase=excluded.phase, group_name=excluded.group_name
    """, (g["gameId"], season, league,
          (g.get("phase") or {}).get("translations", {}).get("f") or (g.get("phase") or {}).get("caption"),
          (g.get("group") or {}).get("caption"),
          g["playDate"], g["teams"]["home"]["teamId"], g["teams"]["away"]["teamId"],
          rs.get("wonSetsHomeTeam") if sets else None, rs.get("wonSetsAwayTeam") if sets else None,
          json.dumps(sets), hall.get("caption"), hall.get("city"), refs))
    return bool(sets)


def fetch_pdf(season, game_id):
    url = f"{BASE}/api/game-center/download/statistics/{season}{(season + 1) % 100:02d}/Men/{game_id}"
    try:
        data = http(url)
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None
        raise
    time.sleep(0.5)  # politesse envers le serveur
    return data if data.startswith(b"%PDF") else None


def download_pdf(season, game_id):
    path = PDF_DIR / f"{game_id}.pdf"
    if path.exists() and path.stat().st_size > 1000:
        return path
    data = fetch_pdf(season, game_id)
    if data is None:
        return None
    PDF_DIR.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def refresh_pdf(season, game_id):
    """Retélécharge une feuille signalée incomplète. True si la fédération en a publié une
    autre version (elle remplace alors la copie locale et sera réimportée)."""
    data = fetch_pdf(season, game_id)
    path = PDF_DIR / f"{game_id}.pdf"
    if data is None or (path.exists() and path.read_bytes() == data):
        return False
    path.write_bytes(data)
    return True


# Feuille saisie de façon incomplète par le statisticien (ex. Lausanne – Colombier du 07.11.2026) :
# contres attribués à personne, points d'attaque classés en « fautes adverses ».
# Elle reste importée telle quelle ; l'app l'affiche avec une alerte.
OP_ERR_SHARE_MAX = 0.5   # d'habitude 25-40 % des points d'une équipe


def assess_sheet(con, game_id):
    rows = con.execute("""
        SELECT t.team_id, tm.name, t.blk_pts, o.att_blo opp_blocked,
               SUM(s.won_op_err) op_err, SUM(s.won_srv + s.won_att + s.won_blk + s.won_op_err) won
        FROM team_game t
        JOIN team_game o ON o.game_id = t.game_id AND o.set_no = 0 AND o.team_id <> t.team_id
        JOIN team_game s ON s.game_id = t.game_id AND s.team_id = t.team_id AND s.set_no > 0
        JOIN teams tm ON tm.team_id = t.team_id
        WHERE t.game_id = ? AND t.set_no = 0 GROUP BY t.team_id""", (game_id,)).fetchall()
    issues = []
    for r in rows:
        # Un contre gagnant de l'équipe = une attaque adverse contrée : les deux doivent concorder
        if not r["blk_pts"] and (r["opp_blocked"] or 0) >= 3:
            issues.append({"team": r["name"], "kind": "blocks", "opp_blocked": r["opp_blocked"]})
        if r["won"] and r["op_err"] / r["won"] > OP_ERR_SHARE_MAX:
            issues.append({"team": r["name"], "kind": "op_err", "share": round(100 * r["op_err"] / r["won"]),
                           "points": r["op_err"], "won": r["won"]})
    con.execute("UPDATE games SET stats_quality=? WHERE game_id=?",
                (json.dumps(issues, ensure_ascii=False) if issues else None, game_id))
    return issues


def check_sheet(teams, n_sets):
    """Refuse une feuille incohérente (PDF incomplet, mise en page inattendue) plutôt que
    d'importer des chiffres faux : elle sera retéléchargée au passage suivant."""
    if len(teams) != 2:
        raise ValueError(f"{len(teams)} équipes lues")
    for t in teams:
        if not t["players"] or not t["total"]:
            raise ValueError("bloc d'équipe vide")
        for k in ("pts_tot", "srv_tot", "rec_tot", "att_tot", "att_pts", "blk_pts"):
            if sum(p[k] for p in t["players"]) != t["total"][k]:
                raise ValueError(f"somme des joueurs ≠ total d'équipe ({k})")
        if len(t["sets"]) != n_sets:
            raise ValueError(f"{len(t['sets'])} sets sur la feuille, {n_sets} au résultat officiel")


def import_stats(con, game_id, home_id, away_id, pdf_path, n_sets):
    teams = parse_stats.parse(pdf_path)
    check_sheet(teams, n_sets)
    con.execute("DELETE FROM player_game WHERE game_id=?", (game_id,))
    con.execute("DELETE FROM team_game WHERE game_id=?", (game_id,))
    con.execute("DELETE FROM team_phase WHERE game_id=?", (game_id,))
    for team, team_id in zip(teams, (home_id, away_id)):  # le PDF liste l'équipe recevante en premier
        on_sheet = set()
        for p in team["players"]:
            p["name"] = NAME_FIXES.get(p["name"], p["name"])
            # Même joueur sous une autre orthographe (« Lois » / « Loïs », prénom en plus ou en moins)
            pid = names.find_player(con, team_id, p["name"], exclude=on_sheet)
            if pid is None:
                pid = con.execute("INSERT INTO players(team_id, name) VALUES (?,?)",
                                  (team_id, p["name"])).lastrowid
            else:
                names.rename(con, pid, p["name"])
            on_sheet.add(pid)
            cols = ["game_id", "player_id", "team_id"] + [k for k in p if k != "name"]
            con.execute(f"INSERT INTO player_game({','.join(cols)}) VALUES ({','.join('?' * len(cols))})",
                        [game_id, pid, team_id] + [p[k] for k in p if k != "name"])
        ph = team.get("phase") or {}
        if ph:
            cols = ["game_id", "team_id"] + list(ph)
            con.execute(f"INSERT INTO team_phase({','.join(cols)}) VALUES ({','.join('?' * len(cols))})",
                        [game_id, team_id] + list(ph.values()))
        for set_no, row in [(0, team["total"] or {})] + sorted(team["sets"].items()):
            cols = ["game_id", "team_id", "set_no"] + list(row)
            con.execute(f"INSERT INTO team_game({','.join(cols)}) VALUES ({','.join('?' * len(cols))})",
                        [game_id, team_id, set_no] + list(row.values()))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--season", type=int, default=2026, help="année de début de saison (2026 = 2026/27)")
    ap.add_argument("--league", type=int, default=7088, help="id de ligue (7088 = LNA Hommes 2026/27)")
    ap.add_argument("--reparse", action="store_true", help="réimporter aussi les matchs déjà traités")
    ap.add_argument("--rosters", choices=["auto", "always", "never"], default="auto",
                    help="effectifs officiels : auto = après une nouvelle feuille ou une fois par jour")
    a = ap.parse_args()

    con = db.connect()
    db.set_meta(con, "last_check", now_iso())
    con.commit()
    try:
        run(con, a)
    except Exception as e:
        db.set_meta(con, "last_error", f"{now_iso()} {e}")
        con.commit()
        raise


def now_iso():
    return datetime.now().isoformat(timespec="seconds")


def run(con, a):
    games = fetch_games(a.season, a.league)
    print(f"{len(games)} matchs trouvés")
    played = [g for g in games if upsert_game(con, g, a.season, a.league)]
    con.commit()
    # Noms corrigés : les fiches déjà en base prennent aussi la bonne orthographe
    # (OR IGNORE : si la bonne fiche existe déjà, la fusion ci-dessous les réunit)
    for bad, good in NAME_FIXES.items():
        con.execute("UPDATE OR IGNORE players SET name=? WHERE name=?", (good, bad))
    # Fiches en double déjà en base (même joueur, orthographe différente selon les feuilles)
    for keep, dup in names.merge_duplicates(con):
        print(f"Joueur en double fusionné : « {dup} » → « {keep} »")
    con.commit()

    done = {r[0] for r in con.execute("SELECT game_id FROM games WHERE stats_status='ok'")}
    # Feuilles signalées incomplètes : on guette une version corrigée pendant 14 jours
    for (gid,) in con.execute("""SELECT game_id FROM games WHERE stats_quality IS NOT NULL
                                 AND play_date >= datetime('now', '-14 days')""").fetchall():
        try:
            if refresh_pdf(a.season, gid):
                print(f"  {gid} : nouvelle version de la feuille publiée, réimport")
                done.discard(gid)
        except Exception as e:
            print(f"  {gid} : revérification impossible ({e})")
    new = 0
    for g in played:
        gid = g["gameId"]
        if gid in done and not a.reparse:
            continue
        label = f'{gid} {g["teams"]["home"]["caption"]} – {g["teams"]["away"]["caption"]}'
        pdf = None
        try:
            pdf = download_pdf(a.season, gid)
            if pdf is None:
                status = "missing"   # pas encore publiée : on réessaiera au passage suivant
            else:
                import_stats(con, gid, g["teams"]["home"]["teamId"], g["teams"]["away"]["teamId"], pdf,
                             len(g["setResults"]))
                status = "ok"
                new += 1
        except Exception as e:
            con.rollback()   # pas d'import partiel
            if pdf is not None:
                pdf.unlink(missing_ok=True)   # PDF douteux : le retélécharger au prochain passage
            status = f"error: {e}"
        con.execute("UPDATE games SET stats_status=? WHERE game_id=?", (status, gid))
        con.commit()
        print(f"  {label}: {status}")
    print(f"Terminé : {len(played)} matchs joués, {new} feuille(s) importée(s).")
    flagged = []
    for (gid,) in con.execute("SELECT game_id FROM games WHERE stats_status='ok'").fetchall():
        if assess_sheet(con, gid):
            flagged.append(gid)
    con.commit()
    if flagged:
        print(f"Feuilles officielles incomplètes (importées avec alerte) : {flagged}")
    if new:
        db.set_meta(con, "last_import", now_iso())
    db.set_meta(con, "last_ok", now_iso())
    db.set_meta(con, "last_error", "")

    # Postes, nationalité et fiche : effectifs officiels, puis déduction des postes manquants.
    # Les effectifs bougent peu : on ne les relit qu'après une nouvelle feuille ou une fois par jour.
    last = db.get_meta(con, "rosters_at")
    stale = not last or datetime.now() - datetime.fromisoformat(last) > timedelta(hours=20)
    if a.rosters == "always" or (a.rosters == "auto" and (new or stale)):
        linked = positions.apply_rosters(con)
        db.set_meta(con, "rosters_at", now_iso())
        print(f"Effectifs : {linked} joueurs reliés.")
    guessed = positions.infer_positions(con)
    con.commit()
    missing = con.execute("SELECT COUNT(*) FROM players WHERE position IS NULL").fetchone()[0]
    print(f"Postes : {len(guessed)} déduits des feuilles, {missing} joueurs sans poste.")


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    main()
