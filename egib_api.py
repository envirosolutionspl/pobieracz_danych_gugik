from qgis.utils import iface
from .utils import MessageUtils, NetworkUtils
from lxml import etree

from .constants import EGIB_WFS_URL, TIMEOUT_MS, NAZWA_ZBIORU_EGIB


class EgibAPI:
    def __init__(self):
        self.network_utils = NetworkUtils()

    def getWfsDict(self, filter_name_lowercase):
        data_dict = {}
        is_success, content = self.network_utils.fetchContent(
            EGIB_WFS_URL, timeout_ms=TIMEOUT_MS * 2
        )
        if not is_success:
            MessageUtils.pushLogWarning(
                f"Błąd pobierania danych EGiB: {content}"
            )
            MessageUtils.pushWarning(iface, "Ostrzeżenie:", content)
            return

        root = etree.HTML(content)
        table = root.xpath('.//table[contains(@class, "table")]')[0]
        if table is None:
            return

        for row in table.iterfind(".//tr"):
            cells = [cell for cell in row.iterfind("td")]
            if len(cells) < 7:
                continue
            nazwa_zbioru = next(cells[3].itertext()).strip()

            if nazwa_zbioru.lower() == filter_name_lowercase:
                teryt = next(cells[4].itertext()).strip()
                link_element = cells[16].find("a")
                link = (
                    link_element.get("href")
                    if link_element is not None
                    else ""
                )
                data_dict[teryt] = link.split("?")[0] if link else ""
        first_part = "https://mapy.geoportal.gov.pl/wss/ext/"

        data_dict.update(
            {
                "2062": f"{first_part}PowiatoweBazyEwidencjiGruntow/2062"
            }
        )
        data_dict.update(
            {
                "2007": f"{first_part}PowiatoweBazyEwidencjiGruntow/2007"
            }
        )

        return data_dict

    def getWfsEgibDict(self):
        return self.getWfsDict(NAZWA_ZBIORU_EGIB)
