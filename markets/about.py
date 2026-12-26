"""About page (docs/about.html): what the site does, how a bet is chosen, what's covered, how picks are
scored, responsible gambling and who made it.

Rebuild after changing sites or competitions:  python -m markets.about
"""
from __future__ import annotations

import html
from pathlib import Path

from . import theme
from .site import CSS
from .usbooks import CLUBS, NATIONAL, SITES

ROOT = Path(__file__).resolve().parent.parent

PAGE_CSS = """
.about h2{margin-top:0}.about .section+.section{padding-top:0}
.facts{color:var(--ink2);padding-left:20px;margin:0}.facts li{margin:8px 0}.facts b{color:var(--ink)}
.help{background:var(--bg2);border-radius:var(--r);padding:22px 24px}
.help p{margin:0 0 8px}.help p:last-child{margin:0}
"""


def build() -> str:
    e = html.escape
    books = [n for n, k in SITES.values() if k == "Sportsbook"]
    markets = [n for n, k in SITES.values() if k != "Sportsbook"]
    leagues = list(CLUBS.values())
    return f"""<!doctype html><html lang=en><head>{theme.HEAD}
{theme.meta("about.html", "About · Today's Soccer Bets",
            "How Today's Soccer Bets chooses each bet, which sites and competitions it covers, and how its picks are scored.")}
<style>{CSS}{PAGE_CSS}</style></head><body class=about>
{theme.nav("about")}
<section class=hero><div class=wrap>
<p class=eyebrow>About</p>
<h1>About Today's Soccer Bets.</h1>
<p class=lede>A free daily list of soccer bets where one site's odds are better than all the sites together say they should be.</p>
</div></section>

<section class=section><div class=wrap>
<h2>How a bet is chosen.</h2>
<div class=cards>
<div class=card><h3>Collect the odds.</h3><p>Every site's odds for every bet, through The Odds API. Prediction-market prices are
converted to what you get after their trading fee (Kalshi 0.07 &times; p &times; (1&minus;p) per $1 contract,
Polymarket 0.05 &times; p &times; (1&minus;p)).</p></div>
<div class=card><h3>Work out what's expected.</h3><p>Each site's odds become chances with its margin removed (Kalshi and
Polymarket before their fee), then the chances from every site that prices the bet (at least two) are averaged. Kalshi and
Polymarket count three times as much as a sportsbook, because when they disagree, the sportsbooks usually move toward them by
kickoff. A site whose chance is
far from all the others' (15 points or more) is left out as a likely mistake. That gives every outcome's expected chance.</p></div>
<div class=card><h3>Find the bets that beat it.</h3><p>A bet is listed when a site's odds pay more than its expected chance
deserves. Gaps over 25% are left out as likely stale or mistyped prices. Heavy favorites (shorter than &minus;600) are only listed
if they're expected to return at least $3 per $100: they pay so little that a small error in the expected chance can wipe out their edge.</p></div>
</div>
</div></section>

<section class=section id=covered><div class=wrap>
<h2>What's covered.</h2>
<ul class=facts>
<li><b>Sportsbooks:</b> {e(', '.join(books))}.</li>
<li><b>Prediction markets:</b> {e(' and '.join(markets))}.</li>
<li><b>Club competitions:</b> {e(', '.join(leagues))}.</li>
<li><b>National teams:</b> {e(', '.join(NATIONAL.values()))}. The research behind the
method used club matches, so national team picks haven't been tested the same way.</li>
<li><b>Bets:</b> the match result and total goals for every match. On match day (or the day before, for early kickoffs), corners, cards, player bets and more are added.</li>
<li><b>Updates:</b> the odds are refreshed every morning, New York time. Once a match kicks off, it disappears from the lists.</li>
</ul>
</div></section>

<section class=section><div class=wrap>
<h2>Keeping score.</h2>
<ul class=facts>
<li>Every bet listed on the homepage is saved at the price first shown.</li>
<li>Later daily updates before kickoff check it again against the latest odds. Still beating what’s expected at the last check is the
fairest test this site can run, because by then the odds have taken in more news. (The last check is usually about 11 hours before
kickoff, so the final team news isn’t in yet. Bets first listed in the last update before kickoff don’t get a second check.)</li>
<li>After the match it's settled from the final score, assuming $100 on each bet. Corners and cards in the six leagues are
settled from each game's statistics. Player bets aren't counted, because there's no free record of who scored or shot.</li>
<li>Every result is on the <a href="results.html">Results</a> page, where you can filter by won, lost, league or site.</li>
</ul>
</div></section>

<section class=section><div class=wrap>
<h2>Bet responsibly.</h2>
<div class=help>
<p>This is a study of pricing, not betting advice. A bet that beats what's expected still loses often.</p>
<p>You must be of legal age (21 in most states) and in a state where sports betting is legal.</p>
<p>If gambling stops being fun, call or text <b>1-800-GAMBLER</b>.</p>
</div>
</div></section>

<section class=section><div class=wrap>
<h2>Who made it.</h2>
<p class=sub>I’m <a href="https://hughod.com/">Hugh O’Donnell</a>, a first-year master’s student in data science at Stevens Institute of Technology, graduating in May 2028. Before that I studied chemical engineering at Northeastern University. I built this site in Python to study how accurately betting markets price soccer matches, and to find the bets they get wrong.</p>
<p class=sub>I’m also working with two classmates on <a href="https://github.com/munipa/Faircall2">FairCall</a>, a machine learning project that audits MLB umpires’ ball-strike calls.</p>
<p class=sub><a href="https://hughod.com/">hughod.com</a> · <a href="mailto:hugh@coolabah.org">hugh@coolabah.org</a> · <a href="https://www.linkedin.com/in/hughfodonnell/">LinkedIn</a> · <a href="https://github.com/HughFOD">GitHub</a> · <a href="{theme.REPO_URL}">This site’s code</a></p>
</div></section>
{theme.footer()}
</body></html>"""


if __name__ == "__main__":
    (ROOT / "docs" / "about.html").write_text(build())
    print("wrote docs/about.html")
