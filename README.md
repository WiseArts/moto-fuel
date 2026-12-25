# moto-fuel

If you're like me and don't like "winging it" too much on long-distance motorcycle
adventures, you've probably spent a lot of time in your favorite map or motorcycle
app, or even tried to plan a trip with your favorite AI model.

Every attempt I made ran into trouble. One AI told me a leg was about 100 miles.
Google Maps said 141, which is farther than I can go on a tank. So I made some better
rules, and turned them into a handy app that's always ready for me and my moto
friends to use!

Put in the details that matter for your ride:

- start and end points
- travel day and time
- your ideal distance per leg, plus a min and max, in miles or kilometers
- the fuel your bike needs
- when you'd like to stop for lunch, if you want one planned
- how far you like to ride in a day, for trips with overnight stops
- your own stops and places to stay, like a friend's house or a rental

It pulls in Google Maps data, checks the gas stations and distances along the way, and
picks fuel stops that fit your ride. If a stretch is too long for your tank, you'll know
before you leave.

Plain Python 3.9+, no dependencies. Works as a page in your browser, from the
command line, or as an MCP tool for AI apps.

## What you get

Made-up example:

     #   Mile   Leg  Arrive    Stop
     1     98    98  Sat 07:30 Example Travel Center, 100 Example Rd, Sampletown
                               4.4 stars (812) | 24h | MUST TOP OFF: 62 dry miles ahead
          171    73  Sat 08:55 Exampleville

Plus thin and dry stretches, and a Google Maps link through every stop to send to
your phone. Trips with more than nine stops get several links.

## Set up

1. In [Google Cloud](https://console.cloud.google.com/), create a project with
   billing, and enable **Routes API** and **Places API (New)**.
2. Create an API key and restrict it to those two APIs.
3. Set a budget alert, and a daily quota on Places Text Search. The alert only
   emails you; the quota is what stops spending.
4. Give the tool your key: set `GOOGLE_MAPS_API_KEY`, or on a Mac store it in the
   Keychain (it prompts for the key):

       security add-generic-password -a "$USER" -s moto-fuel-google-key -w

Your key stays on your computer and is sent only to Google.

## Use

### In your browser

    python3 fuel.py --web

This opens a page on your own computer. Enter a trip to see its stops, legs, and
dry stretches on a strip drawn to scale. Only your computer can open the page, and
it stops making searches after 300 until you restart it.

### Command line

    python3 fuel.py "Fallon, NV" "Delta, UT"
    python3 fuel.py "Fallon, NV" "Delta, UT" --date 2027-06-05 --depart 06:00
    python3 fuel.py "Fallon, NV" "Delta, UT" --via "Eureka, NV"
    python3 fuel.py "Fallon, NV" "Denver, CO" --per-day 400
    python3 fuel.py "Fallon, NV" "Denver, CO" --stop 45 "Ely, NV" --sleep "Moab, UT"
    python3 fuel.py "Munich" "Füssen" --units km --fuel 95 --legs 80 120 150
    python3 fuel.py "Fallon, NV" "Delta, UT" --all   # every station

- `--legs MIN TARGET MAX`: leg lengths (default 70 100 115 miles, or 110 160 185 km). **Set MAX for
  your own bike**, below its real range.
- `--fuel`: the lowest grade your bike needs: `regular`, `midgrade`, `premium` (the
  default), `91`, `95`, `"95 E10"`, `98` or `any`. Better grades count too.
- `--units km`: every distance and speed, typed and shown, is in kilometers.
- `--speed`: your average moving speed (default 65 mph or 100 km/h).
- `--date`: avoids stations closed that day. `--depart` checks them at your arrival
  time and an hour after.
- `--lunch 12:00`: finds a sit-down lunch near where you'll be (needs `--date` and
  `--depart`). `--lunch-pick 2` plans around the second choice instead.
- `--per-day 400`: splits the trip into days of about that length and suggests hotels.
  `--hotel-pick 1,2` uses the second choice on the second night. `--lunch-pick` takes a
  list too, one number per day.
- `--via PLACE` passes through a place, `--stop MINUTES PLACE` spends time there, and
  `--sleep PLACE` ends the day there. List them in the order you'll reach them, up to 10
  in all.
- `--max-off`: how far from the route to look (default 2 miles, or about 3 km).
- `--max-requests`: stops a run before it makes more searches than this
  (default 200).
- `--inspect`: prints one raw station, to see what Google returns.

The exit code is 2 when a leg is over MAX.

### In AI apps (MCP)

`fuel.py --mcp` serves one tool, `plan_fuel_stops`. For Claude Code:

    claude mcp add --scope user moto-fuel -- python3 /full/path/to/fuel.py --mcp

Other apps take the same command in their MCP settings. A server run stops after
300 searches, so a looping agent can't run up a bill.

## How it chooses

In this order: never go over MAX if stations allow it, avoid stations closed on
the day, make the fewest stops, then pick the best stations (24 hours, travel
centers, 4.2+ stars with enough reviews, your fuel grade, close to the exit). It checks
every chosen leg against Google's driving distance and chooses again if one is
over MAX.

Flags: MUST TOP OFF (50+ miles without gas ahead), thin (25+), closed, long leg,
fuel grade unknown or not listed, low rating, few reviews. Cardlock/CNG, unverified
and temporarily closed places are never chosen.

### Outside the US

Google's data varies by country. I tried one or two routes in each of these in
December 2026, so treat this as a first look:

| Country | What Google had |
|---|---|
| Canada, UK, Germany, Spain | Fuel prices and grades for most stations |
| Australia | Prices for about 4 in 10 stations on a remote route |
| Mexico, Japan | No fuel grades, so every station says "unknown" |

Where a country has no prices, a station with under 10 reviews counts only if it has
posted hours, and is flagged "few reviews". Elsewhere it needs 10 reviews or a gasoline
price. Places listing only LPG or CNG never count.

Pump numbers differ too: US and Canadian 91 is about the same as 95 elsewhere. The
number choices use the numbers outside North America. `95` means without E10; pick
`"95 E10"` if your bike can take it. Check your owner's manual.

### Lunch

It searches only the stretch you'll be riding around lunchtime, and near any fuel stop
within an hour of it. It leaves out fast food, counter-service spots like coffee and
sandwich shops, places it knows will be closed, and anything under 4 stars or 30
reviews. It prefers places within a mile of a fuel stop, at 4.2+ stars. You get up to
three choices. Later arrival times allow 50 minutes for the meal, and the detour counts
toward your leg limit.

### Overnight stops

Set your distance per day and the trip is split into days, each ending at a hotel. A last
day can run 10% long, so you don't stop just short of home. Hotels come from the last 50
miles or so of each day's ride. They need 4+ stars, 50+ reviews and an open gas station
within 3 miles; 4.2+ stars, 100+ reviews and dinner within half a mile rank higher. You
get up to three, in different towns where possible, with the address, phone and a link to
read reviews. **It's a shortlist:** the tool doesn't know prices, vacancies or town size,
and doesn't read the reviews.

Staying somewhere of your own? Add it as an overnight stay and the day ends there, with
no hotel search for that night. You can mix both.

Each evening ends with a fill-up near your bed. The miles from that station to bed count
toward the next morning's first leg. If there's no gas near your own place, the plan says
so and starts the next day with those miles already on the tank.

## Cost

Changing the date, departure time or leg lengths of a trip you just planned is free:
the page and the MCP tool keep its stations in memory for up to an hour. They're never
saved to disk, and closing the app clears them. "Refresh stations" searches again.

Lunch usually adds 5 to 10 searches a day, and a hotel search 10 to 20 a night (your own
places to stay add none). Google counts food and hotels separately from stations, with
their own 1,000 free a month, then $35 per 1,000.

The tool counts its searches each month and shows the total. The count is kept in
`usage.log`, next to the code, and covers only this copy of the tool.

About 7 station searches per 100 miles. In December 2026 Google gave 1,000 of
these a month free, then charged $40 per 1,000, so a 1,000-mile trip used about 75
searches, or $3 once past the free amount. Route requests are cheaper and have
their own free 10,000. Check
[current prices](https://developers.google.com/maps/billing-and-pricing/pricing).

## Limits

- Plans assume a full tank at the start.
- Station data can be wrong or out of date. Call ahead before relying on a remote
  stop, and carry spare fuel where a miss would strand you.
- Many stations have no fuel grade data. "Not listed" doesn't mean it isn't sold.
- Google only knows holiday hours for the next 7 days.
- Arrival times assume your average speed and 18 minutes per fuel stop, in the starting point's
  time zone. The only extra time they allow for is a planned lunch and your own stops.
- Every day starts at the same time. For a rest day, plan the trip in two parts.
- Google returns only a sample of stations for each search. The tool uses short
  searches and searches long gaps again, but could still miss one.
- **No GPX export.** Google's terms don't allow exporting its station details or
  using them with a non-Google map. Use the Google Maps link instead. For the same
  reason, plans aren't saved to disk.

This tool uses Google Maps features. Your use of them is subject to the
[Google Maps End User Additional Terms](https://maps.google.com/help/terms_maps/)
and the [Google Privacy Policy](https://policies.google.com/privacy). The places
you enter are sent to Google. Not affiliated with Google.

## Roadmap

1. **Branding and design:** a name, logo and colors that fit a full trip planner, and
   a more polished page.
2. **Swap a stop:** click another station on the strip and see the legs update.
3. **Worth a stop:** attractions and roadside oddities near the route, with fuel
   replanned around your picks.
4. **Map view:** the same plan on a Google map.
5. **Better arrival times:** time zones.
6. **Easier sharing:** a simpler way for friends to use it, without the terminal or a
   Google key of their own.

Maybe later: GPX export using OpenStreetMap stations.

## Test

    python3 -m unittest discover tests

## License

[MIT](LICENSE)
