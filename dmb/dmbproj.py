#!/usr/bin/env python3
"""MWBL / Diamond Mind Baseball defensive-rating projector.

Projects next-disk DMB fielding ratings (range, error rate, OF arm, catcher arm, PB)
from a completed MLB season, with probability bands.

Usage
  python3 dmbproj.py --year 2026 --teams Havana,Onett --out proj.csv
  python3 dmbproj.py --year 2026 --players "Randy Arozarena,Steven Kwan" --out proj.csv
  python3 dmbproj.py --year 2026 --players "Alex Bregman" --mlbam 571970 --out fa.csv
  Players not on an MWBL roster (auction free agents) are projected too, with team "FA".
  If a free agent's name matches several MLB players, pass his MLBAM id with --mlbam.

Inputs (directory --data, default ./mwbl/dmb):
  ratings_history.txt   DMB ratings from MWBL roster pages, one line per player-season:
                        yy|Full Name|age|primary_pos|pos:Rating/err ... OF:arm Cthr:arm PB:n
                        (yy = sim number = MLB season, e.g. 25 = Sim25 = 2025 season)
  bref_fielding.csv     Baseball-Reference fielding by year/pos/name: inn, tz, drs, good, ofarm_r
                        (drs = Rdrs, good = Rgood, ofarm_r = OF arm runs). Needs every training
                        year plus the target year.
Rosters: <year>/contracts.csv and <year>/war.csv are downloaded fresh from deisjj/mwbl-data
  on every run (never a stale local copy), so team projections always use the current
  rosters for --year. Pass --roster-dir DIR to use local copies instead (offline / testing).
Downloaded and cached automatically (shell can reach these): MLB Stats API fielding,
Baseball Savant OAA by position, OF arm strength, catcher fielding run value.
"""
import argparse, csv, io, json, os, re, sys, unicodedata, urllib.request, warnings
import numpy as np, pandas as pd
warnings.filterwarnings('ignore')
from statsmodels.miscmodels.ordinal_model import OrderedModel
from sklearn.model_selection import KFold

G = {1: 'Pr', 2: 'Fr', 3: 'Av', 4: 'Vg', 5: 'Ex'}
INV = {v: k for k, v in G.items()}
GRP = {'lf': 'of', 'rf': 'of', 'cf': 'of', '2b': 'if', '3b': 'if', 'ss': 'if', '1b': '1b', 'c': 'c'}
POSN = {'C': 'c', '1B': '1b', '2B': '2b', '3B': '3b', 'SS': 'ss', 'LF': 'lf', 'CF': 'cf', 'RF': 'rf'}
PNUM = {'1b': 3, '2b': 4, '3b': 5, 'ss': 6, 'lf': 7, 'cf': 8, 'rf': 9}
SAV = 'https://baseballsavant.mlb.com'
REPO = 'https://raw.githubusercontent.com/deisjj/mwbl-data/main'

def norm(s):
    s = unicodedata.normalize('NFD', str(s)).encode('ascii', 'ignore').decode().lower()
    s = re.sub(r'\b(jr|sr|ii|iii|iv)\b\.?', '', s); s = re.sub(r'[^a-z ]', '', s)
    return ' '.join(s.split())

def get(url, path):
    if not os.path.exists(path) or os.path.getsize(path) < 100:
        req = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0'})
        open(path, 'wb').write(urllib.request.urlopen(req, timeout=60).read())
    return path

def fetch_roster(Y, cache, roster_dir=''):
    """Return (contracts_path, war_path, source) for season Y, fetched fresh unless roster_dir given."""
    if roster_dir:
        c, w = f'{roster_dir}/contracts.csv', f'{roster_dir}/war.csv'
        if not os.path.exists(c): sys.exit(f'no contracts.csv in {roster_dir}')
        return c, w, os.path.abspath(roster_dir)
    out = []
    for f in ('contracts.csv', 'war.csv'):
        path = f'{cache}/{Y}_{f}'; url = f'{REPO}/{Y}/{f}?nocache={int(__import__("time").time())}'
        try:
            req = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0', 'Cache-Control': 'no-cache'})
            open(path, 'wb').write(urllib.request.urlopen(req, timeout=60).read())
        except Exception as e:
            if f == 'contracts.csv': sys.exit(f'could not download {Y}/contracts.csv ({e}); use --roster-dir')
            path = ''
        out.append(path)
    return out[0], out[1], f'{REPO}/{Y}/'

def inn(s):
    a, b = (str(s).split('.') + ['0'])[:2]; return int(a) + int(b) / 3

def load_mlb(years, cache):
    os.makedirs(cache, exist_ok=True)
    rows, oaa, arm, frv = [], [], [], []
    for y in years:
        p = get(f'https://statsapi.mlb.com/api/v1/stats?stats=season&group=fielding&season={y}&playerPool=all&limit=10000&sportId=1&gameType=R', f'{cache}/fld{y}.json')
        for sp in json.load(open(p))['stats'][0]['splits']:
            ab = sp['position']['abbreviation']
            if ab not in POSN: continue
            st = sp['stat']
            rows.append(dict(year=y, pid=sp['player']['id'], name=sp['player']['fullName'], pos=POSN[ab], inn=inn(st.get('innings', '0')),
                             po=st.get('putOuts', 0), a=st.get('assists', 0), e=st.get('errors', 0),
                             sb=st.get('stolenBases', 0), cs=st.get('caughtStealing', 0), pb=st.get('passedBall', 0)))
        for ps, n in PNUM.items():
            p = get(f'{SAV}/leaderboard/outs_above_average?type=Fielder&startYear={y}&endYear={y}&split=no&team=&range=year&min=1&pos={n}&roles=&viz=hide&csv=true', f'{cache}/oaa{y}_{n}.csv')
            for r in csv.DictReader(open(p, encoding='utf-8-sig')):
                oaa.append(dict(year=y, pid=int(r['player_id']), pos=ps, oaa=float(r['outs_above_average'])))
        p = get(f'{SAV}/leaderboard/arm-strength?type=player&year={y}&minThrows=1&pos=&team=&csv=true', f'{cache}/arm{y}.csv')
        for r in csv.DictReader(open(p, encoding='utf-8-sig')):
            try: arm.append(dict(year=y, pid=int(r['player_id']), mph=float(r['arm_of'] or 'nan')))
            except Exception: pass
        p = get(f'{SAV}/leaderboard/fielding-run-value?gameType=Regular&seasonStart={y}&seasonEnd={y}&type=fielder&position=&minInn=0&team=&sortColumn=total_runs&sortDirection=desc&split=no&csv=true', f'{cache}/frv{y}.csv')
        for r in csv.DictReader(open(p, encoding='utf-8-sig')):
            if r.get('catching_runs'):
                frv.append(dict(year=y, pid=int(r['id']), framing=float(r['framing_runs'] or 0), blocking=float(r['blocking_runs'] or 0)))
    fld = pd.DataFrame(rows).groupby(['year', 'pid', 'pos'], as_index=False).agg(
        {'name': 'first', 'inn': 'sum', 'po': 'sum', 'a': 'sum', 'e': 'sum', 'sb': 'sum', 'cs': 'sum', 'pb': 'sum'})
    fld['ch'] = fld.po + fld.a + fld.e
    return fld, pd.DataFrame(oaa), pd.DataFrame(arm), pd.DataFrame(frv)

def load_ratings(path, fld):
    ids = {}
    for r in fld[['year', 'name', 'pid']].drop_duplicates().itertuples():
        ids.setdefault((r.year, norm(r.name)), set()).add(r.pid)
    out = []
    for line in open(path):
        s, name, age, ppos, toks = line.rstrip('\n').split('|')
        y = 2000 + int(s); c = ids.get((y, norm(name)))
        if not c or len(c) > 1: continue
        pid = next(iter(c)); d = dict(t.split(':') for t in toks.split())
        for k, v in d.items():
            if '/' in v:
                g, er = v.split('/')
                out.append(dict(year=y, pid=pid, name=name, pos=k, rng=INV[g], err=int(er),
                                ofarm=INV.get(d.get('OF')), cthr=INV.get(d.get('Cthr'))))
    return pd.DataFrame(out).drop_duplicates(['year', 'pid', 'pos'])

def interval(p, classes, level=0.8):
    best = None
    for i in range(len(p)):
        for j in range(i, len(p)):
            if p[i:j + 1].sum() >= level and (best is None or j - i < best[1] - best[0]
                                               or (j - i == best[1] - best[0] and p[i:j + 1].sum() > p[best[0]:best[1] + 1].sum())):
                best = (i, j)
    return classes[best[0]], classes[best[1]]

def ordfit(train, cols, target, pred):
    y = train[target].astype(int); classes = sorted(y.unique())
    def fit(tr):
        X = tr[cols].copy(); X = X.loc[:, X.std() > 0]
        m = OrderedModel(pd.Categorical(tr[target].astype(int), categories=classes, ordered=True), X, distr='logit').fit(method='bfgs', disp=False, maxiter=2000)
        return m, X.columns
    cov = acc = n = 0
    for tri, tei in KFold(5, shuffle=True, random_state=0).split(train):
        m, cc = fit(train.iloc[tri]); P = m.predict(train.iloc[tei][cc].values)
        for p, t in zip(P, y.iloc[tei]):
            lo, hi = interval(p, classes); cov += lo <= t <= hi; acc += classes[int(np.argmax(p))] == t; n += 1
    m, cc = fit(train)
    return (m.predict(pred[cc].values) if len(pred) else []), classes, round(cov / n, 2), round(acc / n, 2)

def row(r, kind, pos, innv, p, cl, **kw):
    lo, hi = interval(p, cl)
    return dict(pid=r.pid, kind=kind, pos=pos, inn=round(innv), proj=G[cl[int(np.argmax(p))]], p_proj=round(float(p.max()), 2),
                band=f'{G[lo]}–{G[hi]}' if lo != hi else G[lo],
                dist=' '.join(f'{G[c]}{int(round(x * 100))}' for c, x in zip(cl, p) if x >= 0.05), **kw)

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--year', type=int, required=True, help='completed MLB season driving the new disk')
    ap.add_argument('--teams', default=''); ap.add_argument('--players', default='')
    ap.add_argument('--data', default='mwbl/dmb'); ap.add_argument('--out', default='dmb_projections.csv')
    ap.add_argument('--mlbam', default='', help='comma-separated MLBAM ids to project (e.g. free agents with ambiguous names)')
    ap.add_argument('--roster-dir', default='', help='use contracts.csv/war.csv from this folder instead of downloading <year>/ from the repo')
    a = ap.parse_args(); Y = a.year; D = a.data
    fld, oaa, arm, frv = load_mlb(range(Y - 7, Y + 1), f'{D}/cache')
    rat = load_ratings(f'{D}/ratings_history.txt', fld)
    rat = rat[rat.year < Y]
    print('training rating rows', len(rat), 'years', sorted(rat.year.unique()), file=sys.stderr)

    # ---- Baseball-Reference DRS -> rPM proxy (DRS - good plays - OF arm)
    b = pd.read_csv(f'{D}/bref_fielding.csv')
    idx = fld.assign(nn=fld.name.map(norm)).drop_duplicates(['year', 'nn'])[['year', 'nn', 'pid']]
    b['nn'] = b.name.map(norm); b = b.merge(idx, on=['year', 'nn'])
    b['pm'] = b.drs.fillna(0) - b.good.fillna(0) - b.ofarm_r.fillna(0)

    f = fld.merge(oaa, on=['year', 'pid', 'pos'], how='left').merge(b[['year', 'pid', 'pos', 'pm', 'ofarm_r']], on=['year', 'pid', 'pos'], how='left')
    f['grp'] = f.pos.map(GRP)
    S = f.groupby(['year', 'pid', 'grp']).agg(oaa=('oaa', 'sum'), pm=('pm', 'sum'), inn=('inn', 'sum')).reset_index()
    for lag in [1, 2]:
        q = S.copy(); q['year'] += lag
        S = S.merge(q.rename(columns=lambda c: c if c in ('year', 'pid', 'grp') else f'{c}{lag}'), on=['year', 'pid', 'grp'], how='left')
    S = S.fillna(0)
    for v in ['oaa', 'pm']:
        S[f'{v}0'] = S[v] / (S.inn + 300) * 1000
        for l in [1, 2]: S[f'{v}{l}r'] = S[f'{v}{l}'] / (S[f'inn{l}'] + 300) * 1000
    pinn = fld.groupby(['year', 'pid', 'pos']).inn.sum().rename('pinn').reset_index()

    def with_prev(d, col):
        q = rat[['year', 'pid', 'pos', col]].dropna().copy(); q['year'] += 1
        d = d.merge(q.rename(columns={col: 'prev'}), on=['year', 'pid', 'pos'], how='left')
        qg = rat.assign(grp=rat.pos.map(GRP)).groupby(['year', 'pid', 'grp'])[col].mean().reset_index(); qg['year'] += 1
        d = d.merge(qg.rename(columns={col: 'prevg'}), on=['year', 'pid', 'grp'], how='left')
        d['prev'] = d.prev.fillna(d.prevg); d['has_prev'] = d.prev.notna().astype(int)
        d['prev'] = d.prev.fillna(rat[col].mean()); return d.drop(columns='prevg')

    # ---- targets
    cpath, wpath, src = fetch_roster(Y, f'{D}/cache', a.roster_dir)
    con = pd.read_csv(cpath, dtype=str); con = con[con.ID != 'UNK']
    try:
        war = pd.read_csv(wpath, dtype=str)[['ID', 'mlbam']].dropna(); con = con.merge(war, on='ID', how='left')
    except Exception: con['mlbam'] = np.nan
    if a.teams:
        want = [t.strip() for t in a.teams.split(',')]; bad = [t for t in want if t not in set(con.Team)]
        if bad: sys.exit(f'unknown team(s) {bad}; teams in {Y}/contracts.csv: {sorted(con.Team.dropna().unique())}')
        con = con[con.Team.isin(want)]
        print(f'roster {src}contracts.csv: ' + ', '.join(f'{t} {n}' for t, n in con.Team.value_counts().sort_index().items()), file=sys.stderr)
    extra = []  # free agents: requested players who aren't on any MWBL roster
    if a.players:
        want = [x.strip() for x in a.players.split(',') if x.strip()]
        on = set(con.Name.map(norm)); con = con[con.Name.map(norm).isin([norm(x) for x in want])]
        mlb = fld[fld.year >= Y - 1].assign(nn=fld.name.map(norm))
        for x in want:
            if norm(x) in on: continue
            ids = sorted(mlb[mlb.nn == norm(x)].pid.unique())
            if len(ids) == 1: extra.append(int(ids[0]))
            elif not ids: print(f'no MLB fielding found for {x}; skipped', file=sys.stderr)
            else: sys.exit(f'{x} matches several MLB players {ids}; pass the right one with --mlbam')
    if a.mlbam: extra += [int(i) for i in a.mlbam.split(',') if i.strip()]
    last = fld.assign(nn=fld.name.map(norm)).sort_values('year').drop_duplicates('nn', keep='last')[['nn', 'pid']]
    con = con.assign(nn=con.Name.map(norm)).merge(last, on='nn', how='left')
    con['pid'] = pd.to_numeric(con.mlbam, errors='coerce').fillna(con.pid)
    tg = con.dropna(subset=['pid']).rename(columns={'Name': 'name'})[['name', 'Team', 'pid']]; tg['pid'] = tg.pid.astype(int)
    nm = fld.sort_values('year').drop_duplicates('pid', keep='last').set_index('pid').name
    fa = [dict(name=nm.get(i, str(i)), Team='FA', pid=i) for i in extra if i not in set(tg.pid)]
    if fa:
        tg = pd.concat([tg, pd.DataFrame(fa)], ignore_index=True)
        print('free agents: ' + ', '.join(f"{r['name']} ({r['pid']})" for r in fa), file=sys.stderr)
    hp = pinn[(pinn.year == Y) & pinn.pid.isin(tg.pid) & (pinn.pinn > 0)]
    out, calib = [], {}

    # ---- RANGE (non-catchers): ordered logit on 3-yr OAA + rPM rates, prior DMB grade, innings
    cols = ['oaa0', 'oaa1r', 'oaa2r', 'pm0', 'pm1r', 'pm2r', 'prev', 'has_prev', 'loginn']
    tr = rat[rat.year >= Y - 4].assign(grp=lambda x: x.pos.map(GRP)).merge(S, on=['year', 'pid', 'grp']).merge(pinn, on=['year', 'pid', 'pos'], how='left')
    tr = with_prev(tr, 'rng'); tr['loginn'] = np.log1p(tr.pinn.fillna(0))
    pr = hp.assign(grp=hp.pos.map(GRP)).merge(S, on=['year', 'pid', 'grp'], how='left').fillna(0)
    pr = with_prev(pr, 'rng'); pr['loginn'] = np.log1p(pr.pinn)
    for pos in ['1b', '2b', '3b', 'ss', 'lf', 'cf', 'rf']:
        t = tr[tr.pos == pos]; p_ = pr[pr.pos == pos]
        if p_.empty: continue
        P, cl, cov, acc = ordfit(t, cols, 'rng', p_); calib[pos] = (cov, acc)
        out += [row(r, 'range', pos, r.pinn, p, cl) for (_, r), p in zip(p_.iterrows(), P)]
    # ---- CATCHER range: framing + blocking + prior grade (weak signal)
    ctr = rat[(rat.pos == 'c') & (rat.year >= Y - 4)].merge(pinn, on=['year', 'pid', 'pos'], how='left').merge(frv, on=['year', 'pid'], how='left').fillna({'framing': 0, 'blocking': 0})
    ctr['grp'] = 'c'; ctr = with_prev(ctr, 'rng'); ctr['loginn'] = np.log1p(ctr.pinn.fillna(0))
    cpr = hp[hp.pos == 'c'].merge(frv, on=['year', 'pid'], how='left').fillna({'framing': 0, 'blocking': 0}); cpr['grp'] = 'c'
    cpr = with_prev(cpr, 'rng'); cpr['loginn'] = np.log1p(cpr.pinn)
    if len(cpr):
        P, cl, cov, acc = ordfit(ctr, ['framing', 'blocking', 'prev', 'has_prev', 'loginn'], 'rng', cpr); calib['c'] = (cov, acc)
        out += [row(r, 'range', 'c', r.pinn, p, cl) for (_, r), p in zip(cpr.iterrows(), P)]

    # ---- ERROR RATE: deterministic (~99% within +-1 on 2021-25 disks)
    fld['g2'] = fld.pos.where(~fld.pos.isin(['lf', 'cf', 'rf']), 'of')
    f2 = fld.groupby(['year', 'pid', 'g2'], as_index=False)[['e', 'ch', 'inn']].sum()
    lg = f2.groupby(['year', 'g2']).apply(lambda g: g.e.sum() / g.ch.sum()).rename('lgr').reset_index()
    f2 = f2.merge(lg, on=['year', 'g2']); f2 = f2[f2.year == Y]
    f2['raw'] = np.where(f2.ch > 0, f2.e / f2.ch.clip(lower=1) / f2.lgr * 100, 100)
    f2['err'] = (100 + (f2.raw - 100) * (f2.inn / 500).clip(upper=1)).clip(upper=300).round()
    errs = f2.set_index(['pid', 'g2']).err

    # ---- OF ARM: DRS arm runs rate + Statcast arm mph + prior grade
    ofa = f[f.grp == 'of'].groupby(['year', 'pid']).agg(armr=('ofarm_r', 'sum'), ofinn=('inn', 'sum')).reset_index().merge(arm, on=['year', 'pid'], how='left')
    ofa['mph'] = ofa.mph.fillna(ofa.mph.mean()); ofa['armrate'] = ofa.armr / (ofa.ofinn + 300) * 1000
    lab = rat.dropna(subset=['ofarm']).drop_duplicates(['year', 'pid'])[['year', 'pid', 'ofarm']]
    q = lab.copy(); q['year'] += 1; q = q.rename(columns={'ofarm': 'prev'})
    otr = lab[lab.year >= Y - 4].merge(ofa, on=['year', 'pid']).merge(q, on=['year', 'pid'], how='left')
    opr = ofa[(ofa.year == Y) & ofa.pid.isin(tg.pid) & (ofa.ofinn > 0)].merge(q, on=['year', 'pid'], how='left')
    for d in (otr, opr): d['has_prev'] = d.prev.notna().astype(int); d['prev'] = d.prev.fillna(lab.ofarm.mean())
    if len(opr):
        P, cl, cov, acc = ordfit(otr, ['armrate', 'mph', 'prev', 'has_prev'], 'ofarm', opr); calib['OF arm'] = (cov, acc)
        out += [row(r, 'OF arm', 'of', r.ofinn, p, cl) for (_, r), p in zip(opr.iterrows(), P)]

    # ---- CATCHER ARM: steal attempts vs league (deterrence) + regressed CS% + prior grade; PB formula
    cf = fld[fld.pos == 'c'].copy()
    L = cf.groupby('year').apply(lambda g: pd.Series({'lcs': g.cs.sum() / (g.cs.sum() + g.sb.sum()), 'latt': (g.cs.sum() + g.sb.sum()) / g.inn.sum()})).reset_index()
    cf = cf.merge(L, on='year'); cf['att'] = cf.sb + cf.cs
    cf['deter'] = cf.att / cf.inn.clip(lower=1) / cf.latt; cf['rcs'] = (cf.cs + 20 * cf.lcs) / (cf.att + 20) / cf.lcs
    lab = rat.dropna(subset=['cthr']).drop_duplicates(['year', 'pid'])[['year', 'pid', 'cthr']]
    q = lab.copy(); q['year'] += 1; q = q.rename(columns={'cthr': 'prev'})
    ttr = lab[lab.year >= Y - 4].merge(cf, on=['year', 'pid']).merge(q, on=['year', 'pid'], how='left')
    tpr = cf[(cf.year == Y) & cf.pid.isin(tg.pid)].merge(q, on=['year', 'pid'], how='left')
    for d in (ttr, tpr): d['has_prev'] = d.prev.notna().astype(int); d['prev'] = d.prev.fillna(lab.cthr.mean())
    if len(tpr):
        P, cl, cov, acc = ordfit(ttr, ['deter', 'rcs', 'prev', 'has_prev'], 'cthr', tpr); calib['C arm'] = (cov, acc)
        for (_, r), p in zip(tpr.iterrows(), P):
            w = min(1, r.inn / 400); pbv = w * (r.pb / max(r.inn, 1) * 410) + (1 - w) * 4
            out.append(row(r, 'C arm', 'c', r.inn, p, cl, pb=int(round(pbv))))

    o = pd.DataFrame(out)
    if o.empty: print('no projectable players (no MLB fielding innings in', Y, ')'); return
    o = o.merge(tg, on='pid')
    o['err'] = [errs.get((r.pid, 'of' if r.pos in ('lf', 'cf', 'rf') else r.pos), np.nan) if r.kind == 'range' else np.nan for r in o.itertuples()]
    cur = rat[rat.year == Y - 1]
    def prevr(r):
        if r.kind == 'range':
            x = cur[(cur.pid == r.pid) & (cur.pos == r.pos)]
            return f'{G[int(x.rng.iloc[0])]}/{int(x.err.iloc[0])}' if len(x) else ''
        c = 'ofarm' if r.kind == 'OF arm' else 'cthr'; x = cur[cur.pid == r.pid].dropna(subset=[c])
        return G[int(x[c].iloc[0])] if len(x) else ''
    o['prev_rating'] = o.apply(prevr, axis=1)
    if 'pb' not in o: o['pb'] = np.nan
    o['err'] = o.err.map(lambda x: '' if pd.isna(x) else int(x)); o['pb'] = o.pb.map(lambda x: '' if pd.isna(x) else int(x))
    o = o.sort_values(['Team', 'name', 'kind', 'inn'], ascending=[True, True, False, False])
    o = o[['Team', 'name', 'kind', 'pos', 'inn', 'prev_rating', 'proj', 'p_proj', 'band', 'dist', 'err', 'pb']]
    o.columns = ['team', 'name', 'kind', 'pos', f'{Y}_inn', f'sim{Y - 2001}_rating', 'projected', 'prob_projected', 'likely_range',
                 'grade_probabilities_%', 'projected_error_rate', 'catcher_pb']
    o.to_csv(a.out, index=False)
    nofld = sorted(set(tg.name) - set(o.name))
    print(json.dumps({'rows': len(o), 'players': int(o.name.nunique()), 'calibration_cov80_exact': calib,
                      'rostered_without_fielding': len(nofld), 'roster_source': src}, default=str))

if __name__ == '__main__':
    main()
