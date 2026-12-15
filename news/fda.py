from news import http, wires

URL = "https://www.fda.gov/about-fda/contact-fda/stay-informed/rss-feeds/press-releases/rss.xml"


def fetch(m):
    r = http.get(URL)
    return wires.parse_rss(r.content, "fda_press", m)
