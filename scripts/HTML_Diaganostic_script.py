import requests
from bs4 import BeautifulSoup

url = "https://www.icas.org/icas_archive/icas2024/data/alle.htm"
headers = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
}

resp = requests.get(url, headers=headers, timeout=20)
print("Status code:", resp.status_code)
print("HTML length:", len(resp.text))

soup = BeautifulSoup(resp.text, "html.parser")
print("Frames/Iframes:", [f.get("src") for f in soup.find_all(["frame", "iframe"])])
print("Sample <a> hrefs:", [a["href"] for a in soup.find_all("a", href=True)[:15]])
print("\nFirst 800 chars of HTML:\n", resp.text[:800])