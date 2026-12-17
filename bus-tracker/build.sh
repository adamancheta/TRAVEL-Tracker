#!/bin/sh
# Rebuilds the local site pages (and artifact copies in dist/) from src/.
cd "$(dirname "$0")"
mkdir -p dist
NAVCSS='<style>nav.tabs{display:flex;flex-wrap:wrap;gap:6px;font-family:var(--mono);font-size:13px}nav.tabs a{color:var(--muted);text-decoration:none;border:1px solid var(--line);border-radius:999px;padding:4px 14px}nav.tabs a[aria-current]{background:var(--accent);color:var(--accent-ink);border-color:var(--accent)}</style>'
nav() { # $1 = current page
  out="$NAVCSS<nav class=\"tabs\">"
  for p in "/|Bus" "/flights-us.html|US flights" "/flights-intl.html|International flights" "/trips.html|2027 travel"; do
    href=${p%%|*}; label=${p#*|}; cur=""; [ "$href" = "$1" ] && cur=' aria-current="page"'
    out="$out<a href=\"$href\"$cur>$label</a>"
  done
  echo "$out</nav>"
}
wrap() { printf '<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover"></head><body>\n'; cat; printf '\n</body></html>\n'; }
flight() { # $1 = mode, $2 = title
  { echo "<title>$2</title>"; cat src/flight-head.css.html src/flight-body.html; } | sed "s/__MODE__/$1/"
}
flight us "Logan Cheap US Flights" > dist/flights-us.html
flight intl "Logan Cheap International Flights" > dist/flights-intl.html
cp src/bus-board.html dist/bus.html
# Bake the latest prices into the page so the artifact copy works without the server.
python3 -c 'import json, trip_prices as t; s = open("src/trips.html").read(); open("dist/trips.html", "w").write(s.replace("/*SNAPSHOT*/null", json.dumps(t.status()).replace("</", "<\\/")))'
sed "s#<!--NAV:bus-->#$(nav /)#" dist/bus.html | wrap > index.html
sed "s#<!--NAV-->#$(nav /flights-us.html)#" dist/flights-us.html | wrap > flights-us.html
sed "s#<!--NAV-->#$(nav /flights-intl.html)#" dist/flights-intl.html | wrap > flights-intl.html
sed "s#<!--NAV-->#$(nav /trips.html)#" dist/trips.html | wrap > trips.html
