"""Where headlines can come from: a catalogue of public feeds by country, city and topic, and news APIs with keys.

The catalogue is ordered for the reader's place — their city first, then their country, then the world — with
India covered in the most depth. Every address in it answered with a feed when it was last checked (see
`CHECKED`); outlets change their feeds without notice, so a feed that stops working shows its error on the Desk
instead of failing silently.

News APIs are optional extras. Each needs its own key from Settings → Keys and reports whether it is set up and
whether its request format was confirmed against the provider's documentation.
"""

from __future__ import annotations

import logging
from datetime import datetime
from email.utils import parsedate_to_datetime
from typing import Any
from urllib.parse import quote_plus

from . import secrets
from .errors import ToolError

log = logging.getLogger(__name__)

CHECKED = "2026-12-10"  # when the catalogue addresses were last fetched and parsed
TIMEOUT_S = 12.0
_TRANSPORT: Any = None  # tests put an httpx.MockTransport here

# (id, name, url, country, city, topics, language, interval_minutes)
_FEEDS: tuple[tuple[str, str, str, str, str, tuple[str, ...], str, int], ...] = (
    # ---- India: national ---------------------------------------------------------------------------------
    ("in-hindu", "The Hindu — National", "https://www.thehindu.com/news/national/feeder/default.rss", "IN", "", ("news",), "en", 30),
    ("in-toi", "Times of India — Top stories", "https://timesofindia.indiatimes.com/rssfeedstopstories.cms", "IN", "", ("news",), "en", 20),
    ("in-toi-india", "Times of India — India", "https://timesofindia.indiatimes.com/rssfeeds/-2128936835.cms", "IN", "", ("news",), "en", 30),
    ("in-ie", "The Indian Express — India", "https://indianexpress.com/section/india/feed/", "IN", "", ("news",), "en", 30),
    ("in-ht", "Hindustan Times — India", "https://www.hindustantimes.com/feeds/rss/india-news/rssfeed.xml", "IN", "", ("news",), "en", 30),
    ("in-ndtv", "NDTV — Top stories", "https://feeds.feedburner.com/ndtvnews-top-stories", "IN", "", ("news",), "en", 20),
    ("in-ndtv-india", "NDTV — India", "https://feeds.feedburner.com/ndtvnews-india-news", "IN", "", ("news",), "en", 30),
    ("in-indiatoday", "India Today", "https://www.indiatoday.in/rss/home", "IN", "", ("news",), "en", 30),
    ("in-mint", "Mint — News", "https://www.livemint.com/rss/news", "IN", "", ("news", "business"), "en", 30),
    ("in-et", "The Economic Times — Top stories", "https://economictimes.indiatimes.com/rssfeedstopstories.cms", "IN", "", ("business", "news"), "en", 30),
    ("in-bs", "Business Standard — Top stories", "https://www.business-standard.com/rss/home_page_top_stories.rss", "IN", "", ("business", "news"), "en", 30),
    ("in-pib", "PIB — Government press releases", "https://pib.gov.in/RssMain.aspx?ModId=6&Lang=1&Regid=3", "IN", "", ("government", "news"), "en", 60),
    ("in-scroll", "Scroll.in", "https://feeds.feedburner.com/ScrollinArticles.rss", "IN", "", ("news",), "en", 60),
    ("in-news18", "News18 — India", "https://www.news18.com/rss/india.xml", "IN", "", ("news",), "en", 30),
    ("in-bbc", "BBC — India", "https://feeds.bbci.co.uk/news/world/asia/india/rss.xml", "IN", "", ("news",), "en", 30),
    # ---- India: Hindi ---------------------------------------------------------------------------------------
    ("in-bbc-hindi", "BBC Hindi", "https://feeds.bbci.co.uk/hindi/rss.xml", "IN", "", ("news",), "hi", 30),
    ("in-ndtv-hindi", "NDTV India (Hindi)", "https://feeds.feedburner.com/ndtvkhabar-latest", "IN", "", ("news",), "hi", 30),
    ("in-aajtak", "Aaj Tak", "https://www.aajtak.in/rssfeeds/?id=home", "IN", "", ("news",), "hi", 30),
    # ---- India: topics ---------------------------------------------------------------------------------------
    ("in-et-markets", "The Economic Times — Markets", "https://economictimes.indiatimes.com/markets/rssfeeds/1977021501.cms", "IN", "", ("business", "markets"), "en", 20),
    ("in-mint-markets", "Mint — Markets", "https://www.livemint.com/rss/markets", "IN", "", ("business", "markets"), "en", 20),
    ("in-hindu-business", "The Hindu — Business", "https://www.thehindu.com/business/feeder/default.rss", "IN", "", ("business",), "en", 45),
    ("in-bs-markets", "Business Standard — Markets", "https://www.business-standard.com/rss/markets-106.rss", "IN", "", ("business", "markets"), "en", 30),
    ("in-ndtv-profit", "NDTV Profit", "https://feeds.feedburner.com/ndtvprofit-latest", "IN", "", ("business",), "en", 45),
    ("in-toi-business", "Times of India — Business", "https://timesofindia.indiatimes.com/rssfeeds/1898055.cms", "IN", "", ("business",), "en", 45),
    ("in-ie-tech", "The Indian Express — Technology", "https://indianexpress.com/section/technology/feed/", "IN", "", ("technology",), "en", 60),
    ("in-gadgets360", "Gadgets 360", "https://feeds.feedburner.com/gadgets360-latest", "IN", "", ("technology",), "en", 60),
    ("in-toi-tech", "Times of India — Technology", "https://timesofindia.indiatimes.com/rssfeeds/66949542.cms", "IN", "", ("technology",), "en", 60),
    ("in-mint-tech", "Mint — Technology", "https://www.livemint.com/rss/technology", "IN", "", ("technology",), "en", 60),
    ("in-hindu-tech", "The Hindu — Technology", "https://www.thehindu.com/sci-tech/technology/feeder/default.rss", "IN", "", ("technology",), "en", 60),
    ("in-hindu-cricket", "The Hindu — Cricket", "https://www.thehindu.com/sport/cricket/feeder/default.rss", "IN", "", ("sport", "cricket"), "en", 45),
    ("in-cricinfo", "ESPNcricinfo", "https://www.espncricinfo.com/rss/content/story/feeds/0.xml", "IN", "", ("sport", "cricket"), "en", 30),
    ("in-toi-sport", "Times of India — Sports", "https://timesofindia.indiatimes.com/rssfeeds/4719148.cms", "IN", "", ("sport",), "en", 45),
    ("in-ie-sport", "The Indian Express — Sports", "https://indianexpress.com/section/sports/feed/", "IN", "", ("sport",), "en", 45),
    ("in-ndtv-sport", "NDTV Sports", "https://feeds.feedburner.com/ndtvsports-latest", "IN", "", ("sport",), "en", 45),
    ("in-imd", "IMD — District nowcast warnings", "https://mausam.imd.gov.in/imd_latest/contents/dist_nowcast_rss.php", "IN", "", ("alerts", "weather"), "en", 20),
    ("in-ndma", "NDMA — Official alerts (SACHET)", "https://sachet.ndma.gov.in/cap_public_website/rss/rss_india.xml", "IN", "", ("alerts", "weather"), "en", 15),
    # ---- India: cities ---------------------------------------------------------------------------------------
    ("in-delhi-hindu", "The Hindu — Delhi", "https://www.thehindu.com/news/cities/Delhi/feeder/default.rss", "IN", "Delhi", ("news", "local"), "en", 30),
    ("in-delhi-toi", "Times of India — Delhi", "https://timesofindia.indiatimes.com/rssfeeds/-2128839596.cms", "IN", "Delhi", ("news", "local"), "en", 30),
    ("in-delhi-ie", "The Indian Express — Delhi", "https://indianexpress.com/section/cities/delhi/feed/", "IN", "Delhi", ("news", "local"), "en", 30),
    ("in-delhi-ht", "Hindustan Times — Delhi", "https://www.hindustantimes.com/feeds/rss/cities/delhi-news/rssfeed.xml", "IN", "Delhi", ("news", "local"), "en", 30),
    ("in-mumbai-hindu", "The Hindu — Mumbai", "https://www.thehindu.com/news/cities/mumbai/feeder/default.rss", "IN", "Mumbai", ("news", "local"), "en", 30),
    ("in-mumbai-toi", "Times of India — Mumbai", "https://timesofindia.indiatimes.com/rssfeeds/-2128838597.cms", "IN", "Mumbai", ("news", "local"), "en", 30),
    ("in-mumbai-ie", "The Indian Express — Mumbai", "https://indianexpress.com/section/cities/mumbai/feed/", "IN", "Mumbai", ("news", "local"), "en", 30),
    ("in-mumbai-ht", "Hindustan Times — Mumbai", "https://www.hindustantimes.com/feeds/rss/cities/mumbai-news/rssfeed.xml", "IN", "Mumbai", ("news", "local"), "en", 30),
    ("in-blr-hindu", "The Hindu — Bengaluru", "https://www.thehindu.com/news/cities/bangalore/feeder/default.rss", "IN", "Bengaluru", ("news", "local"), "en", 30),
    ("in-blr-toi", "Times of India — Bengaluru", "https://timesofindia.indiatimes.com/rssfeeds/-2128833038.cms", "IN", "Bengaluru", ("news", "local"), "en", 30),
    ("in-blr-ie", "The Indian Express — Bengaluru", "https://indianexpress.com/section/cities/bangalore/feed/", "IN", "Bengaluru", ("news", "local"), "en", 30),
    ("in-blr-ht", "Hindustan Times — Bengaluru", "https://www.hindustantimes.com/feeds/rss/cities/bengaluru-news/rssfeed.xml", "IN", "Bengaluru", ("news", "local"), "en", 30),
    ("in-chennai-hindu", "The Hindu — Chennai", "https://www.thehindu.com/news/cities/chennai/feeder/default.rss", "IN", "Chennai", ("news", "local"), "en", 30),
    ("in-chennai-toi", "Times of India — Chennai", "https://timesofindia.indiatimes.com/rssfeeds/2950623.cms", "IN", "Chennai", ("news", "local"), "en", 30),
    ("in-chennai-ie", "The Indian Express — Chennai", "https://indianexpress.com/section/cities/chennai/feed/", "IN", "Chennai", ("news", "local"), "en", 30),
    ("in-kolkata-hindu", "The Hindu — Kolkata", "https://www.thehindu.com/news/cities/kolkata/feeder/default.rss", "IN", "Kolkata", ("news", "local"), "en", 30),
    ("in-kolkata-toi", "Times of India — Kolkata", "https://timesofindia.indiatimes.com/rssfeeds/-2128830821.cms", "IN", "Kolkata", ("news", "local"), "en", 30),
    ("in-kolkata-ie", "The Indian Express — Kolkata", "https://indianexpress.com/section/cities/kolkata/feed/", "IN", "Kolkata", ("news", "local"), "en", 30),
    ("in-hyd-hindu", "The Hindu — Hyderabad", "https://www.thehindu.com/news/cities/Hyderabad/feeder/default.rss", "IN", "Hyderabad", ("news", "local"), "en", 30),
    ("in-hyd-toi", "Times of India — Hyderabad", "https://timesofindia.indiatimes.com/rssfeeds/-2128816011.cms", "IN", "Hyderabad", ("news", "local"), "en", 30),
    ("in-hyd-ie", "The Indian Express — Hyderabad", "https://indianexpress.com/section/cities/hyderabad/feed/", "IN", "Hyderabad", ("news", "local"), "en", 30),
    ("in-pune-toi", "Times of India — Pune", "https://timesofindia.indiatimes.com/rssfeeds/-2128821991.cms", "IN", "Pune", ("news", "local"), "en", 30),
    ("in-pune-ie", "The Indian Express — Pune", "https://indianexpress.com/section/cities/pune/feed/", "IN", "Pune", ("news", "local"), "en", 30),
    ("in-pune-ht", "Hindustan Times — Pune", "https://www.hindustantimes.com/feeds/rss/cities/pune-news/rssfeed.xml", "IN", "Pune", ("news", "local"), "en", 30),
    ("in-amd-toi", "Times of India — Ahmedabad", "https://timesofindia.indiatimes.com/rssfeeds/-2128821153.cms", "IN", "Ahmedabad", ("news", "local"), "en", 30),
    ("in-amd-ie", "The Indian Express — Ahmedabad", "https://indianexpress.com/section/cities/ahmedabad/feed/", "IN", "Ahmedabad", ("news", "local"), "en", 30),
    # ---- World -------------------------------------------------------------------------------------------------
    ("w-bbc", "BBC — World", "https://feeds.bbci.co.uk/news/world/rss.xml", "world", "", ("news", "world"), "en", 30),
    ("w-aljazeera", "Al Jazeera", "https://www.aljazeera.com/xml/rss/all.xml", "world", "", ("news", "world"), "en", 30),
    ("w-guardian", "The Guardian — World", "https://www.theguardian.com/world/rss", "world", "", ("news", "world"), "en", 30),
    ("w-npr", "NPR — World", "https://feeds.npr.org/1004/rss.xml", "world", "", ("news", "world"), "en", 45),
    ("w-dw", "DW — Top stories", "https://rss.dw.com/rdf/rss-en-all", "world", "", ("news", "world"), "en", 45),
    ("w-france24", "France 24", "https://www.france24.com/en/rss", "world", "", ("news", "world"), "en", 45),
    ("w-abc-au", "ABC News (Australia) — Top stories", "https://www.abc.net.au/news/feed/51120/rss.xml", "world", "", ("news", "world"), "en", 45),
    ("w-cbc", "CBC — World", "https://www.cbc.ca/webfeed/rss/rss-world", "world", "", ("news", "world"), "en", 45),
    # ---- Topics (worldwide) ------------------------------------------------------------------------------------
    ("t-bbc-tech", "BBC — Technology", "https://feeds.bbci.co.uk/news/technology/rss.xml", "world", "", ("technology",), "en", 60),
    ("t-ars", "Ars Technica", "https://feeds.arstechnica.com/arstechnica/index", "world", "", ("technology",), "en", 60),
    ("t-verge", "The Verge", "https://www.theverge.com/rss/index.xml", "world", "", ("technology",), "en", 60),
    ("t-techcrunch", "TechCrunch", "https://techcrunch.com/feed/", "world", "", ("technology",), "en", 60),
    ("t-hn", "Hacker News — Front page", "https://hnrss.org/frontpage", "world", "", ("technology",), "en", 60),
    ("t-bbc-business", "BBC — Business", "https://feeds.bbci.co.uk/news/business/rss.xml", "world", "", ("business",), "en", 60),
    ("t-cnbc", "CNBC — Top news", "https://www.cnbc.com/id/100003114/device/rss/rss.html", "world", "", ("business", "markets"), "en", 45),
    ("t-guardian-business", "The Guardian — Business", "https://www.theguardian.com/business/rss", "world", "", ("business",), "en", 60),
    ("t-bbc-science", "BBC — Science and environment", "https://feeds.bbci.co.uk/news/science_and_environment/rss.xml", "world", "", ("science",), "en", 90),
    ("t-nature", "Nature", "https://www.nature.com/nature.rss", "world", "", ("science",), "en", 180),
    ("t-sciencedaily", "ScienceDaily — Top science", "https://www.sciencedaily.com/rss/top/science.xml", "world", "", ("science",), "en", 120),
    ("t-nasa", "NASA", "https://www.nasa.gov/feed/", "world", "", ("science",), "en", 180),
    ("t-bbc-sport", "BBC — Sport", "https://feeds.bbci.co.uk/sport/rss.xml", "world", "", ("sport",), "en", 45),
    ("t-espn", "ESPN — Top headlines", "https://www.espn.com/espn/rss/news", "world", "", ("sport",), "en", 45),
    ("t-guardian-sport", "The Guardian — Sport", "https://www.theguardian.com/sport/rss", "world", "", ("sport",), "en", 60),
    # ---- Official alerts ---------------------------------------------------------------------------------------
    ("a-usgs", "USGS — Significant earthquakes (week)", "https://earthquake.usgs.gov/earthquakes/feed/v1.0/summary/significant_week.atom", "world", "", ("alerts", "earthquake"), "en", 15),
    ("a-usgs-45", "USGS — Earthquakes magnitude 4.5+ (day)", "https://earthquake.usgs.gov/earthquakes/feed/v1.0/summary/4.5_day.atom", "world", "", ("alerts", "earthquake"), "en", 15),
    ("a-gdacs", "GDACS — Global disaster alerts", "https://www.gdacs.org/xml/rss.xml", "world", "", ("alerts", "weather"), "en", 20),
    ("a-who", "WHO — News", "https://www.who.int/rss-feeds/news-english.xml", "world", "", ("alerts", "health"), "en", 180),
    ("a-nws", "US National Weather Service — Active alerts", "https://api.weather.gov/alerts/active.atom", "US", "", ("alerts", "weather"), "en", 15),
    # ---- United States -----------------------------------------------------------------------------------------
    ("us-nyt", "The New York Times — Home page", "https://rss.nytimes.com/services/xml/rss/nyt/HomePage.xml", "US", "", ("news",), "en", 30),
    ("us-npr", "NPR — News", "https://feeds.npr.org/1001/rss.xml", "US", "", ("news",), "en", 30),
    ("us-nbc", "NBC News", "https://feeds.nbcnews.com/nbcnews/public/news", "US", "", ("news",), "en", 30),
    ("us-cbs", "CBS News", "https://www.cbsnews.com/latest/rss/main", "US", "", ("news",), "en", 30),
    ("us-guardian", "The Guardian — US", "https://www.theguardian.com/us-news/rss", "US", "", ("news",), "en", 45),
    # ---- United Kingdom ----------------------------------------------------------------------------------------
    ("gb-bbc", "BBC — UK", "https://feeds.bbci.co.uk/news/uk/rss.xml", "GB", "", ("news",), "en", 30),
    ("gb-guardian", "The Guardian — UK", "https://www.theguardian.com/uk-news/rss", "GB", "", ("news",), "en", 30),
    ("gb-sky", "Sky News", "https://feeds.skynews.com/feeds/rss/home.xml", "GB", "", ("news",), "en", 30),
    ("gb-independent", "The Independent — UK", "https://www.independent.co.uk/news/uk/rss", "GB", "", ("news",), "en", 45),
    # ---- Canada ------------------------------------------------------------------------------------------------
    ("ca-cbc", "CBC — Top stories", "https://www.cbc.ca/webfeed/rss/rss-topstories", "CA", "", ("news",), "en", 30),
    ("ca-cbc-canada", "CBC — Canada", "https://www.cbc.ca/webfeed/rss/rss-canada", "CA", "", ("news",), "en", 30),
    ("ca-global", "Global News", "https://globalnews.ca/feed/", "CA", "", ("news",), "en", 30),
    # ---- Australia ---------------------------------------------------------------------------------------------
    ("au-abc", "ABC News — Just in", "https://www.abc.net.au/news/feed/2942460/rss.xml", "AU", "", ("news",), "en", 30),
    ("au-guardian", "The Guardian — Australia", "https://www.theguardian.com/australia-news/rss", "AU", "", ("news",), "en", 30),
    ("au-smh", "The Sydney Morning Herald", "https://www.smh.com.au/rss/feed.xml", "AU", "", ("news",), "en", 30),
    # ---- Germany -----------------------------------------------------------------------------------------------
    ("de-tagesschau", "Tagesschau", "https://www.tagesschau.de/index~rss2.xml", "DE", "", ("news",), "de", 30),
    ("de-spiegel", "Der Spiegel — Schlagzeilen", "https://www.spiegel.de/schlagzeilen/index.rss", "DE", "", ("news",), "de", 30),
    ("de-dw", "DW — Deutsch", "https://rss.dw.com/rdf/rss-de-all", "DE", "", ("news",), "de", 45),
    # ---- France ------------------------------------------------------------------------------------------------
    ("fr-lemonde", "Le Monde — À la une", "https://www.lemonde.fr/rss/une.xml", "FR", "", ("news",), "fr", 30),
    ("fr-franceinfo", "franceinfo — Les titres", "https://www.francetvinfo.fr/titres.rss", "FR", "", ("news",), "fr", 30),
    ("fr-france24", "France 24 — Français", "https://www.france24.com/fr/rss", "FR", "", ("news",), "fr", 45),
    # ---- Japan -------------------------------------------------------------------------------------------------
    ("jp-nhk", "NHK ニュース", "https://www3.nhk.or.jp/rss/news/cat0.xml", "JP", "", ("news",), "ja", 30),
    ("jp-japantimes", "The Japan Times", "https://www.japantimes.co.jp/feed/", "JP", "", ("news",), "en", 45),
    # ---- Singapore ---------------------------------------------------------------------------------------------
    ("sg-cna", "CNA — Latest", "https://www.channelnewsasia.com/api/v1/rss-outbound-feed?_format=xml", "SG", "", ("news",), "en", 30),
    ("sg-st", "The Straits Times — Singapore", "https://www.straitstimes.com/news/singapore/rss.xml", "SG", "", ("news",), "en", 30),
    # ---- United Arab Emirates ----------------------------------------------------------------------------------
    ("ae-gulfnews", "Gulf News", "https://gulfnews.com/feed", "AE", "", ("news",), "en", 30),
    ("ae-khaleej", "Khaleej Times", "https://www.khaleejtimes.com/stories.rss", "AE", "", ("news",), "en", 30),
    ("ae-national", "The National", "https://www.thenationalnews.com/arc/outboundfeeds/rss/?outputType=xml", "AE", "", ("news",), "en", 45),
    # ---- Brazil ------------------------------------------------------------------------------------------------
    ("br-agencia", "Agência Brasil — Últimas notícias", "https://agenciabrasil.ebc.com.br/rss/ultimasnoticias/feed.xml", "BR", "", ("news",), "pt", 30),
    # ---- South Africa ------------------------------------------------------------------------------------------
    ("za-tsa", "The South African", "https://www.thesouthafrican.com/feed/", "ZA", "", ("news",), "en", 45),
    ("za-dm", "Daily Maverick", "https://www.dailymaverick.co.za/dmrss/", "ZA", "", ("news",), "en", 45),
    # ---- India — more topics --------------------------------------------------------------------------------------
    ("in-livemint", "Livemint — Latest", "https://www.livemint.com/rss/news", "IN", "", ("news", "business"), "en", 30),
    ("in-businessline", "The Hindu BusinessLine", "https://www.thehindubusinessline.com/news/feeder/default.rss", "IN", "", ("business", "markets"), "en", 30),
    ("in-moneycontrol", "Moneycontrol — Markets", "https://www.moneycontrol.com/rss/marketreports.xml", "IN", "", ("business", "markets"), "en", 30),
    ("in-firstpost", "Firstpost", "https://www.firstpost.com/rss/india.xml", "IN", "", ("news",), "en", 30),
    ("in-theprint", "The Print", "https://theprint.in/feed/", "IN", "", ("news",), "en", 30),
    ("in-scroll", "Scroll.in", "https://scroll.in/rss/all", "IN", "", ("news",), "en", 30),
    ("in-thewire", "The Wire", "https://thewire.in/feed", "IN", "", ("news",), "en", 30),
    ("in-news18", "News18 — India", "https://www.news18.com/commonfeeds/v1/eng/rss/india.xml", "IN", "", ("news",), "en", 30),
    ("in-cricbuzz", "Cricbuzz — Cricket", "https://www.cricbuzz.com/rss/cb-top", "IN", "", ("sport", "cricket"), "en", 30),
    ("in-espncricinfo", "ESPNcricinfo", "https://www.espncricinfo.com/rss/content/story/feeds/0.xml", "IN", "", ("sport", "cricket"), "en", 30),
    # ---- India — Hindi --------------------------------------------------------------------------------------------
    ("in-hi-aajtak", "Aaj Tak", "https://www.aajtak.in/feeds/india-news.xml", "IN", "", ("news",), "hi", 30),
    ("in-hi-abp", "ABP News Hindi", "https://www.abplive.com/news/india/feed", "IN", "", ("news",), "hi", 30),
    # ---- More world / topic ---------------------------------------------------------------------------------------
    ("w-reuters", "Reuters — World", "https://www.reutersagency.com/feed/", "world", "", ("news", "world"), "en", 30),
    ("w-ap", "AP News", "https://rsshub.app/apnews/topics/apf-topnews", "world", "", ("news", "world"), "en", 30),
    ("t-wired", "Wired", "https://www.wired.com/feed/rss", "world", "", ("technology",), "en", 60),
    ("t-zdnet", "ZDNet", "https://www.zdnet.com/news/rss.xml", "world", "", ("technology",), "en", 60),
    ("t-engadget", "Engadget", "https://www.engadget.com/rss.xml", "world", "", ("technology",), "en", 60),
    ("t-9to5mac", "9to5Mac", "https://9to5mac.com/feed/", "world", "", ("technology",), "en", 60),
    ("t-9to5google", "9to5Google", "https://9to5google.com/feed/", "world", "", ("technology",), "en", 60),
    ("t-anandtech", "AnandTech", "https://www.anandtech.com/rss/", "world", "", ("technology",), "en", 90),
    ("t-reuters-biz", "Reuters — Business", "https://www.reutersagency.com/feed/?best-topics=business-finance", "world", "", ("business",), "en", 45),
    ("t-ft", "Financial Times", "https://www.ft.com/?format=rss", "world", "", ("business", "markets"), "en", 45),
    ("t-bloomberg", "Bloomberg", "https://feeds.bloomberg.com/markets/news.rss", "world", "", ("business", "markets"), "en", 30),
    ("t-bbc-health", "BBC — Health", "https://feeds.bbci.co.uk/news/health/rss.xml", "world", "", ("health",), "en", 60),
    ("t-medscape", "Medscape", "https://www.medscape.com/cx/rssfeeds/2286.xml", "world", "", ("health",), "en", 90),
    ("t-space", "Space.com", "https://www.space.com/feeds/all", "world", "", ("science",), "en", 90),
    ("t-newscientist", "New Scientist", "https://www.newscientist.com/feed/home", "world", "", ("science",), "en", 90),
    ("t-guardian-env", "The Guardian — Environment", "https://www.theguardian.com/environment/rss", "world", "", ("science", "weather"), "en", 60),
    # ---- More US --------------------------------------------------------------------------------------------------
    ("us-politico", "Politico", "https://rss.politico.com/politics-news.xml", "US", "", ("news", "politics"), "en", 30),
    ("us-axios", "Axios", "https://api.axios.com/feed/", "US", "", ("news",), "en", 30),
    ("us-washpost", "Washington Post — National", "https://feeds.washingtonpost.com/rss/national", "US", "", ("news",), "en", 30),
    # ---- More UK --------------------------------------------------------------------------------------------------
    ("gb-telegraph", "The Telegraph", "https://www.telegraph.co.uk/rss.xml", "GB", "", ("news",), "en", 45),
    ("gb-bbc-tech", "BBC — UK Technology", "https://feeds.bbci.co.uk/news/technology/rss.xml", "GB", "", ("technology",), "en", 60),
    # ---- Japan / Asia-Pacific -------------------------------------------------------------------------------------
    ("jp-kyodo", "Kyodo News", "https://english.kyodonews.net/rss/all.xml", "JP", "", ("news",), "en", 45),
    ("kr-koreaherald", "The Korea Herald", "https://www.koreaherald.com/common/rss_xml.php?ct=102", "KR", "", ("news",), "en", 45),
    ("tw-focustaiwan", "Focus Taiwan", "https://focustaiwan.tw/rss", "TW", "", ("news",), "en", 45),
    ("id-jakpost", "Jakarta Post", "https://www.thejakartapost.com/rss", "ID", "", ("news",), "en", 45),
    ("ph-inquirer", "Philippine Daily Inquirer", "https://www.inquirer.net/fullfeed", "PH", "", ("news",), "en", 45),
    # ---- Latin America --------------------------------------------------------------------------------------------
    ("mx-eluniversal", "El Universal — México", "https://www.eluniversal.com.mx/rss.xml", "MX", "", ("news",), "es", 45),
    ("ar-lanacion", "La Nación — Argentina", "https://www.lanacion.com.ar/arc/outboundfeeds/rss/?outputType=xml", "AR", "", ("news",), "es", 45),
    ("co-eltiempo", "El Tiempo — Colombia", "https://www.eltiempo.com/rss/titulares.xml", "CO", "", ("news",), "es", 45),
    # ---- Africa ---------------------------------------------------------------------------------------------------
    ("ng-punch", "Punch — Nigeria", "https://punchng.com/feed/", "NG", "", ("news",), "en", 45),
    ("ke-nation", "Daily Nation — Kenya", "https://nation.africa/kenya/rss.xml", "KE", "", ("news",), "en", 45),
    ("eg-ahram", "Ahram Online — Egypt", "https://english.ahram.org.eg/UI/Front/rss.xml", "EG", "", ("news",), "en", 45),
)

# Country names as location services give them → ISO code, and the spellings of cities that have their own feeds.
COUNTRY_CODES: dict[str, str] = {
    "india": "IN", "bharat": "IN", "united states": "US", "united states of america": "US", "usa": "US", "us": "US",
    "united kingdom": "GB", "uk": "GB", "great britain": "GB", "england": "GB", "scotland": "GB", "wales": "GB",
    "canada": "CA", "australia": "AU", "germany": "DE", "deutschland": "DE", "france": "FR", "japan": "JP",
    "singapore": "SG", "united arab emirates": "AE", "uae": "AE", "brazil": "BR", "brasil": "BR",
    "south africa": "ZA", "south korea": "KR", "korea": "KR", "taiwan": "TW",
    "indonesia": "ID", "philippines": "PH", "mexico": "MX", "méxico": "MX",
    "argentina": "AR", "colombia": "CO", "nigeria": "NG", "kenya": "KE", "egypt": "EG",
}
_CITY_ALIASES: dict[str, str] = {
    "new delhi": "Delhi", "delhi": "Delhi", "noida": "Delhi", "gurgaon": "Delhi", "gurugram": "Delhi",
    "ghaziabad": "Delhi", "faridabad": "Delhi", "mumbai": "Mumbai", "bombay": "Mumbai", "navi mumbai": "Mumbai",
    "thane": "Mumbai", "bengaluru": "Bengaluru", "bangalore": "Bengaluru", "chennai": "Chennai", "madras": "Chennai",
    "kolkata": "Kolkata", "calcutta": "Kolkata", "hyderabad": "Hyderabad", "secunderabad": "Hyderabad",
    "pune": "Pune", "pimpri-chinchwad": "Pune", "ahmedabad": "Ahmedabad", "gandhinagar": "Ahmedabad",
}


def country_code(country: str) -> str:
    """ISO code from a country name or code ('' when it is not one this catalogue knows)."""
    text = (country or "").strip()
    if len(text) == 2 and text.isalpha():
        return text.upper()
    return COUNTRY_CODES.get(text.lower(), "")


def _entry(row: tuple[str, str, str, str, str, tuple[str, ...], str, int]) -> dict[str, Any]:
    ident, name, url, country, city, topics, language, interval = row
    return {"id": ident, "name": name, "url": url, "country": country, "city": city, "topics": list(topics),
            "language": language, "interval_minutes": interval}


def _search_feed(name: str, query: str, topics: list[str], interval: int, city: str = "") -> dict[str, Any]:
    return {"id": "", "name": name, "url": f"https://news.google.com/rss/search?q={quote_plus(query)}",
            "country": "", "city": city, "topics": topics, "language": "", "interval_minutes": interval,
            "generated": True}


def catalogue(country_code_: str | None = None, city: str = "", topics: list[str] | None = None,
              language: str | None = None, country_name: str = "") -> list[dict[str, Any]]:
    """Feeds worth following, most local first: the reader's city, then their country, then the world.

    A city or country that has no feeds of its own gets a generated news-search feed so there is always
    something local. `topics` and `language` narrow the list (a feed matches when it shares one topic).
    """
    code = (country_code_ or "").upper()
    wanted = {t.lower() for t in topics or []}
    known_city = _CITY_ALIASES.get((city or "").strip().lower(), "")

    def fits(entry: dict[str, Any]) -> bool:
        if language and entry["language"] and entry["language"] != language:
            return False
        return not wanted or bool(wanted & set(entry["topics"]))

    entries = [_entry(r) for r in _FEEDS]
    local = [e for e in entries if known_city and e["city"] == known_city and e["country"] == code]
    national = [e for e in entries if e["country"] == code and not e["city"]] if code else []
    world = [e for e in entries if e["country"] == "world"]
    out: list[dict[str, Any]] = [e for e in local if fits(e)]
    place = (city or "").strip()
    if place and not wanted - {"news", "local", "weather", "traffic"}:
        if not local and (not wanted or wanted & {"news", "local"}):
            out.append(_search_feed(f"{place} news", place, ["news", "local"], 30, place))
        if not wanted or wanted & {"weather", "traffic", "local"}:
            out.append(_search_feed(f"{place} weather and traffic", f"{place} weather OR traffic OR flood",
                                    ["weather", "traffic", "local"], 20, place))
    out += [e for e in national if fits(e)]
    label = country_name.strip() or code
    if label and not national and (not wanted or "news" in wanted):
        out.append(_search_feed(f"{label} headlines", label, ["news"], 45))
    out += [e for e in world if fits(e)]
    return out


# -------------------------------------------------------------------------------------------------------------
# News APIs (optional, each with its own key)
# -------------------------------------------------------------------------------------------------------------

def _when(text: Any) -> float:
    import time

    if not text:
        return time.time()
    raw = str(text).strip()
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00").replace(" +0000", "+00:00")).timestamp()
    except ValueError:
        pass
    try:
        return parsedate_to_datetime(raw).timestamp()
    except (TypeError, ValueError):
        return time.time()


def _row(title: Any, url: Any, summary: Any = "", source: Any = "", published: Any = None, guid: Any = None) -> dict[str, Any] | None:
    title = " ".join(str(title or "").split())[:300]
    if not title:
        return None
    link = str(url or "")
    return {"guid": str(guid or link or title), "title": title, "url": link if link.startswith("http") else "",
            "summary": " ".join(str(summary or "").split())[:400], "source": " ".join(str(source or "").split())[:80],
            "published": _when(published)}


def _rows(items: Any, build: Any) -> list[dict[str, Any]]:
    out = []
    for item in items if isinstance(items, list) else []:
        if isinstance(item, dict):
            row = build(item)
            if row:
                out.append(row)
    return out


class NewsProvider:
    """One news API. `headlines` returns rows in the shape the feed store takes."""

    id = ""
    label = ""
    key_name = ""
    key_help = ""
    regions = "worldwide"
    verified = False
    doc = ""
    note = ""

    def configured(self) -> bool:
        return bool(secrets.get_key(self.key_name))

    def _key(self) -> str:
        key = secrets.get_key(self.key_name)
        if not key:
            raise ToolError(f"{self.label} needs its key. Add it in Settings → Keys as {self.key_name}.")
        return key

    def _get(self, url: str, params: dict[str, Any], headers: dict[str, str] | None = None) -> Any:
        """GET JSON. Errors never carry the address, because for most providers the key is part of it."""
        import httpx

        clean = {k: v for k, v in params.items() if v not in (None, "")}
        try:
            with httpx.Client(timeout=TIMEOUT_S, transport=_TRANSPORT) as client:
                response = client.get(url, params=clean, headers={"User-Agent": "feed-reader/1.0", **(headers or {})})
        except httpx.HTTPError as exc:
            raise ToolError(f"{self.label} could not be reached ({type(exc).__name__}).") from None
        if response.status_code in (401, 403):
            raise ToolError(f"{self.label} refused the key. Check {self.key_name} in Settings → Keys.")
        if response.status_code == 429:
            raise ToolError(f"{self.label} says the request limit for this key has been reached.")
        if response.status_code >= 400:
            raise ToolError(f"{self.label} answered with an error ({response.status_code}).")
        try:
            return response.json()
        except ValueError:
            raise ToolError(f"{self.label} did not answer with JSON.") from None

    def headlines(self, country: str = "", topic: str = "", query: str = "", limit: int = 20) -> list[dict[str, Any]]:
        raise NotImplementedError

    def parse(self, data: Any) -> list[dict[str, Any]]:
        raise NotImplementedError


class NewsData(NewsProvider):
    """NewsData.io latest news. Docs: https://newsdata.io/documentation (endpoint `/api/1/latest`; the page with
    the parameter table could not be read, so the request format is unconfirmed)."""

    id, label, key_name = "newsdata", "NewsData.io", "newsdata_key"
    key_help = "newsdata.io → sign up → Dashboard → API key (free: 200 requests a day, articles delayed 12 hours)"
    regions = "worldwide; strong India coverage and Indian languages"
    doc = "https://newsdata.io/documentation"
    _TOPICS = {"business": "business", "technology": "technology", "science": "science", "sport": "sports",
               "health": "health", "world": "world", "politics": "politics", "news": "top"}

    def headlines(self, country: str = "", topic: str = "", query: str = "", limit: int = 20) -> list[dict[str, Any]]:
        data = self._get("https://newsdata.io/api/1/latest", {
            "apikey": self._key(), "country": country.lower(), "category": self._TOPICS.get(topic.lower(), ""),
            "q": query, "size": max(1, min(limit, 10))})
        return self.parse(data)

    def parse(self, data: Any) -> list[dict[str, Any]]:
        return _rows((data or {}).get("results"), lambda a: _row(
            a.get("title"), a.get("link"), a.get("description"), a.get("source_name") or a.get("source_id"),
            a.get("pubDate"), a.get("article_id")))


class GNews(NewsProvider):
    """GNews top headlines and search. Docs: https://docs.gnews.io/endpoints/top-headlines-endpoint"""

    id, label, key_name = "gnews", "GNews", "gnews_key"
    key_help = "gnews.io → sign up → Dashboard → API key (free: 100 requests a day, 10 articles each)"
    verified = True
    doc = "https://docs.gnews.io/endpoints/top-headlines-endpoint"
    _TOPICS = {"business": "business", "technology": "technology", "science": "science", "sport": "sports",
               "health": "health", "world": "world", "news": "general", "local": "nation"}

    def headlines(self, country: str = "", topic: str = "", query: str = "", limit: int = 20) -> list[dict[str, Any]]:
        data = self._get("https://gnews.io/api/v4/top-headlines", {
            "apikey": self._key(), "country": country.lower(), "category": self._TOPICS.get(topic.lower(), "general"),
            "q": query, "max": max(1, min(limit, 100))})
        return self.parse(data)

    def parse(self, data: Any) -> list[dict[str, Any]]:
        return _rows((data or {}).get("articles"), lambda a: _row(
            a.get("title"), a.get("url"), a.get("description"), (a.get("source") or {}).get("name"),
            a.get("publishedAt"), a.get("id")))


class NewsApi(NewsProvider):
    """NewsAPI.org top headlines. Docs: https://newsapi.org/docs/endpoints/top-headlines"""

    id, label, key_name = "newsapi", "NewsAPI.org", "newsapi_key"
    key_help = "newsapi.org → Get API key (the free plan is licensed for development and testing only)"
    verified = True
    doc = "https://newsapi.org/docs/endpoints/top-headlines"
    note = "The free plan is for development only, and its country filter currently lists only the United States."
    _TOPICS = {"business": "business", "technology": "technology", "science": "science", "sport": "sports",
               "health": "health", "news": "general"}

    def headlines(self, country: str = "", topic: str = "", query: str = "", limit: int = 20) -> list[dict[str, Any]]:
        params: dict[str, Any] = {"pageSize": max(1, min(limit, 100)), "q": query,
                                  "category": self._TOPICS.get(topic.lower(), "")}
        if country:
            params["country"] = country.lower()
        elif not query and not params["category"]:
            params["category"] = "general"
        data = self._get("https://newsapi.org/v2/top-headlines", params, {"X-Api-Key": self._key()})
        return self.parse(data)

    def parse(self, data: Any) -> list[dict[str, Any]]:
        if isinstance(data, dict) and data.get("status") == "error":
            raise ToolError(f"NewsAPI.org: {str(data.get('message') or data.get('code') or 'request refused')[:160]}")
        return _rows((data or {}).get("articles"), lambda a: _row(
            a.get("title"), a.get("url"), a.get("description"), (a.get("source") or {}).get("name"),
            a.get("publishedAt")))


class Mediastack(NewsProvider):
    """Mediastack live news. Docs: https://mediastack.com/documentation (the parameter reference could not be
    read; written from the published `/v1/news` format, unconfirmed)."""

    id, label, key_name = "mediastack", "Mediastack", "mediastack_key"
    key_help = "mediastack.com → sign up → Dashboard → API access key (free: 100 requests a month)"
    doc = "https://mediastack.com/documentation"
    _TOPICS = {"business": "business", "technology": "technology", "science": "science", "sport": "sports",
               "health": "health", "news": "general"}

    def headlines(self, country: str = "", topic: str = "", query: str = "", limit: int = 20) -> list[dict[str, Any]]:
        data = self._get("https://api.mediastack.com/v1/news", {
            "access_key": self._key(), "countries": country.lower(), "categories": self._TOPICS.get(topic.lower(), ""),
            "keywords": query, "limit": max(1, min(limit, 100)), "sort": "published_desc"})
        return self.parse(data)

    def parse(self, data: Any) -> list[dict[str, Any]]:
        if isinstance(data, dict) and isinstance(data.get("error"), dict):
            raise ToolError(f"Mediastack: {str(data['error'].get('message') or data['error'].get('code'))[:160]}")
        return _rows((data or {}).get("data"), lambda a: _row(
            a.get("title"), a.get("url"), a.get("description"), a.get("source"), a.get("published_at")))


class Guardian(NewsProvider):
    """The Guardian Open Platform content search. Docs: https://open-platform.theguardian.com/documentation/search
    (the page loaded without its parameter table; written from the published `/search` format, unconfirmed)."""

    id, label, key_name = "guardian", "The Guardian", "guardian_key"
    key_help = "open-platform.theguardian.com → Get started → register for a developer key (free, non-commercial)"
    regions = "worldwide in English; UK, US and Australia editions"
    doc = "https://open-platform.theguardian.com/documentation/search"
    _SECTIONS = {"business": "business", "technology": "technology", "science": "science", "sport": "sport",
                 "world": "world", "politics": "politics"}
    _EDITIONS = {"gb": "uk-news", "us": "us-news", "au": "australia-news"}

    def headlines(self, country: str = "", topic: str = "", query: str = "", limit: int = 20) -> list[dict[str, Any]]:
        section = self._SECTIONS.get(topic.lower()) or self._EDITIONS.get(country.lower(), "")
        data = self._get("https://content.guardianapis.com/search", {
            "api-key": self._key(), "q": query, "section": section, "order-by": "newest",
            "show-fields": "trailText", "page-size": max(1, min(limit, 50))})
        return self.parse(data)

    def parse(self, data: Any) -> list[dict[str, Any]]:
        results = ((data or {}).get("response") or {}).get("results")
        return _rows(results, lambda a: _row(
            a.get("webTitle"), a.get("webUrl"), (a.get("fields") or {}).get("trailText"), "The Guardian",
            a.get("webPublicationDate"), a.get("id")))


class NYTimes(NewsProvider):
    """The New York Times Top Stories. Docs: https://developer.nytimes.com/docs/top-stories-product/1/overview
    (not fetched this session; written from the published `/svc/topstories/v2/{section}.json` format, unconfirmed)."""

    id, label, key_name = "nyt", "The New York Times", "nyt_key"
    key_help = "developer.nytimes.com → sign in → Apps → new app → enable Top Stories API → copy the key"
    regions = "United States and world, in English"
    doc = "https://developer.nytimes.com/docs/top-stories-product/1/overview"
    _SECTIONS = {"business": "business", "technology": "technology", "science": "science", "sport": "sports",
                 "health": "health", "world": "world", "politics": "politics"}

    def headlines(self, country: str = "", topic: str = "", query: str = "", limit: int = 20) -> list[dict[str, Any]]:
        section = self._SECTIONS.get(topic.lower()) or ("us" if country.lower() == "us" else "world" if country else "home")
        data = self._get(f"https://api.nytimes.com/svc/topstories/v2/{section}.json", {"api-key": self._key()})
        rows = self.parse(data)
        if query:
            words = query.lower().split()
            rows = [r for r in rows if all(w in f"{r['title']} {r['summary']}".lower() for w in words)]
        return rows[:limit]

    def parse(self, data: Any) -> list[dict[str, Any]]:
        return _rows((data or {}).get("results"), lambda a: _row(
            a.get("title"), a.get("url"), a.get("abstract"), "The New York Times", a.get("published_date"),
            a.get("uri")))


class Currents(NewsProvider):
    """Currents latest news and search. Docs: https://currentsapi.services/en/docs/latest_news"""

    id, label, key_name = "currents", "Currents", "currents_key"
    key_help = "currentsapi.services → Create API key (free: 250 requests a day)"
    verified = True
    doc = "https://currentsapi.services/en/docs/latest_news"
    _TOPICS = {"business": "business", "technology": "technology", "science": "science", "sport": "sports",
               "health": "health", "world": "world", "politics": "politics"}

    def headlines(self, country: str = "", topic: str = "", query: str = "", limit: int = 20) -> list[dict[str, Any]]:
        auth = {"Authorization": f"Bearer {self._key()}"}
        category = self._TOPICS.get(topic.lower(), "")
        if query:  # keywords are accepted only by the search endpoint
            data = self._get("https://api.currentsapi.services/v1/search", {
                "keywords": query, "country": country.upper(), "category": category}, auth)
        else:
            data = self._get("https://api.currentsapi.services/v1/latest-news", {
                "country": country.upper(), "category": category}, auth)
        return self.parse(data)[:limit]

    def parse(self, data: Any) -> list[dict[str, Any]]:
        return _rows((data or {}).get("news"), lambda a: _row(
            a.get("title"), a.get("url"), a.get("description"), a.get("author"), a.get("published"), a.get("id")))


PROVIDERS: dict[str, NewsProvider] = {p.id: p for p in (
    NewsData(), GNews(), Currents(), Mediastack(), NewsApi(), Guardian(), NYTimes())}
_ORDER: dict[str, tuple[str, ...]] = {
    "IN": ("newsdata", "gnews", "currents", "mediastack", "newsapi", "guardian", "nyt"),
    "US": ("nyt", "newsapi", "gnews", "currents", "newsdata", "mediastack", "guardian"),
    "GB": ("guardian", "gnews", "newsdata", "currents", "mediastack", "newsapi", "nyt"),
    "AU": ("guardian", "gnews", "newsdata", "currents", "mediastack", "newsapi", "nyt"),
}
_DEFAULT_ORDER = ("gnews", "newsdata", "currents", "mediastack", "newsapi", "guardian", "nyt")


def order_for(country_code_: str = "") -> list[str]:
    """Provider ids, the ones that cover this country best first."""
    return list(_ORDER.get((country_code_ or "").upper(), _DEFAULT_ORDER))


def status(country_code_: str = "") -> list[dict[str, Any]]:
    """Each news API: whether its key is stored, whether its request format is confirmed, and how to get a key."""
    out = []
    for ident in order_for(country_code_):
        p = PROVIDERS[ident]
        out.append({"id": p.id, "label": p.label, "configured": p.configured(), "verified": p.verified,
                    "regions": p.regions, "key_name": p.key_name, "key_help": p.key_help,
                    "error": "" if p.verified else "Written from the provider's documentation; not yet confirmed.",
                    "note": p.note})
    return out


def headlines(provider: str = "", country: str = "", topic: str = "", query: str = "", limit: int = 20) -> list[dict[str, Any]]:
    """Headlines from one named provider, or from the first configured one for the country. Blocking."""
    if provider:
        chosen = PROVIDERS.get(provider)
        if chosen is None:
            raise ToolError(f"There is no news provider called {provider}. Choose from: {', '.join(PROVIDERS)}.")
        return chosen.headlines(country, topic, query, limit)
    errors = []
    for ident in order_for(country):
        candidate = PROVIDERS[ident]
        if not candidate.configured():
            continue
        try:
            return candidate.headlines(country, topic, query, limit)
        except ToolError as exc:
            errors.append(str(exc))
    if errors:
        raise ToolError(errors[0])
    raise ToolError("No news API key is stored. Add one in Settings → Keys: "
                    + ", ".join(f"{p.label} ({p.key_name})" for p in PROVIDERS.values()) + ".")
