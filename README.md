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
- your ideal miles per leg, plus a min and max
- when you'd like to stop for lunch, if you want one planned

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
it stops making station searches after 300 until you restart it.

### Command line

    python3 fuel.py "Fallon, NV" "Delta, UT"
    python3 fuel.py "Fallon, NV" "Delta, UT" --date 2027-06-05 --depart 06:00
    python3 fuel.py "Fallon, NV" "Delta, UT" --via "Eureka, NV"
    python3 fuel.py "Fallon, NV" "Delta, UT" --all   # every station

- `--legs MIN TARGET MAX`: leg lengths in miles (default 70 100 115). **Set MAX for
  your own bike**, below its real range.
- `--date`: avoids stations closed that day. `--depart` checks them at your arrival
  time and an hour after.
- `--lunch 12:00`: finds a sit-down lunch near where you'll be (needs `--date` and
  `--depart`). `--lunch-pick 2` plans around the second choice instead.
- `--max-off`: how far from the route to look, in miles (default 2).
- `--max-requests`: stops a run before it makes more searches than this
  (default 100).
- `--inspect`: prints one raw station, to see what Google returns.

The exit code is 2 when a leg is over MAX.

### In AI apps (MCP)

`fuel.py --mcp` serves one tool, `plan_fuel_stops`. For Claude Code:

    claude mcp add --scope user moto-fuel -- python3 /full/path/to/fuel.py --mcp

Other apps take the same command in their MCP settings. A server run stops after
300 station searches, so a looping agent can't run up a bill.

## How it chooses

In this order: never go over MAX if stations allow it, avoid stations closed on
the day, make the fewest stops, then pick the best stations (24 hours, travel
centers, 4.2+ stars with enough reviews, premium, close to the exit). It checks
every chosen leg against Google's driving distance and chooses again if one is
over MAX.

Flags: MUST TOP OFF (50+ miles without gas ahead), thin (25+), closed, long leg,
premium unknown or not listed, low rating, few reviews. Cardlock/CNG, unverified
and temporarily closed places are never chosen.

### Lunch

It searches only the stretch you'll be riding around lunchtime, and near any fuel stop
within an hour of it. It leaves out fast food, counter-service spots like coffee and
sandwich shops, places it knows will be closed, and anything under 4 stars or 30
reviews. It prefers places within a mile of a fuel stop, at 4.2+ stars. You get up to
three choices. Later arrival times allow 50 minutes for the meal, and the detour counts
toward your leg limit.

## Cost

Changing the date, departure time or leg lengths of a trip you just planned is free:
the page and the MCP tool keep its stations in memory for up to an hour. They're never
saved to disk, and closing the app clears them. "Refresh stations" searches again.

Lunch usually adds 5 to 10 restaurant searches. Google counts those separately, with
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
- Many stations have no premium data. "Not listed" doesn't mean it isn't sold.
- Google only knows holiday hours for the next 7 days.
- Arrival times assume 65 mph and 18 minutes per fuel stop, in the starting point's
  time zone. The only meal they allow for is a planned lunch.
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

1. **Overnight stops:** split a trip into days, with well-reviewed small-town hotels
   near dinner and fuel.
2. **Riding outside the US:** kilometers, local fuel grades, and station checks that
   work in more countries.
3. **Branding and design:** a name, logo and colors that fit a full trip planner, and
   a more polished page.
4. **Swap a stop:** click another station on the strip and see the legs update.
5. **Worth a stop:** attractions and roadside oddities near the route, with fuel
   replanned around your picks.
6. **Map view:** the same plan on a Google map.
7. **Better arrival times:** time zones.
8. **Easier sharing:** a simpler way for friends to use it, without the terminal or a
   Google key of their own.

Maybe later: GPX export using OpenStreetMap stations.

## Test

    python3 -m unittest discover tests

## License

[MIT](LICENSE)
