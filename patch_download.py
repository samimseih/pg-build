import sys
import os
from urllib.request import urlopen
from urllib.parse import urljoin
from html.parser import HTMLParser

if len(sys.argv) < 3:
    print("Usage: python patch_download.py <cfentry> <prefix> [download_dir]")
    sys.exit(1)

cfentry = sys.argv[1]
prefix = sys.argv[2]
download_dir = os.path.expanduser(sys.argv[3]) if len(sys.argv) > 3 else os.path.expanduser("~/Downloads")

os.makedirs(download_dir, exist_ok=True)

class LinkParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.links = []

    def handle_starttag(self, tag, attrs):
        if tag == "a":
            for k, v in attrs:
                if k == "href":
                    self.links.append(v)

url = cfentry if cfentry.startswith("http") else f"https://commitfest.postgresql.org/patch/{cfentry}"


def get_links(page_url):
    parser = LinkParser()
    parser.feed(urlopen(page_url).read().decode())
    return [urljoin(page_url, l) for l in parser.links]


def is_attachment(link):
    return "/message-id/attachment/" in link


def matches(link):
    return link.split("/")[-1].startswith(prefix)


# The commitfest page only links one attachment per email, so find the
# emails that carry a matching attachment and pull the full set from there.
cf_links = get_links(url)
messages = []
for i, link in enumerate(cf_links):
    if is_attachment(link) and matches(link):
        # The message link follows its attachment link on the CF page.
        for nxt in cf_links[i + 1:]:
            if "/message-id/" in nxt and not is_attachment(nxt):
                if nxt not in messages:
                    messages.append(nxt)
                break

if not messages:
    print(f"No attachments starting with {prefix!r} found on {url}")
    sys.exit(1)

seen = set()
for msg in messages:
    for link in get_links(msg):
        filename = link.split("/")[-1]
        if not is_attachment(link) or not matches(link) or filename in seen:
            continue
        seen.add(filename)
        print("Downloading", link)
        data = urlopen(link).read()
        with open(os.path.join(download_dir, filename), "wb") as f:
            f.write(data)

print(f"Saved {len(seen)} file(s) to:", download_dir)
