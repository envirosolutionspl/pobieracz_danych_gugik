import datetime
from typing import List, Dict, Any
import json
import os
import processing
import sys
import time
from . import PLUGIN_NAME
from qgis.core import (
    Qgis,
    QgsApplication,
    QgsMessageLog,
    QgsCoordinateReferenceSystem,
    QgsCoordinateTransform,
    QgsNetworkAccessManager,
    QgsBlockingNetworkRequest,
    QgsTask,
)
from qgis.PyQt.QtWidgets import QMessageBox, QProgressDialog, QWidget
from qgis.PyQt.QtGui import QIcon, QPalette, QPixmap
from qgis.PyQt.QtNetwork import (
    QNetworkReply,
    QNetworkRequest,
    QNetworkAccessManager,
)
import requests
import ssl
import urllib3
from qgis.PyQt.QtCore import (
    Qt,
    QCoreApplication,
    QUrl,
    QUrlQuery,
    QEventLoop,
    QTimer,
    QT_VERSION_STR,
)
from .constants import (
    TIMEOUT_MS,
    MAX_ATTEMPTS,
    ULDK_URL,
    QT_VER,
    CANCEL_CHECK_MS,
    HTTP_ERROR_THRESHOLD,
    DEFAULT_ENCODING,
    NETWORK_ATTRS,
    ERR_TIMEOUT,
    ERR_NONE,
    ERR_CANCELED,
    REDIRECT_POLICY_NAME,
    REDIRECT_POLICY_NO_LESS_SAFE,
    DEFAULT_REDIRECT_POLICY,
    MSG_FILE_WRITE_ERROR,
    MSG_DOWNLOAD_CANCELED,
    MSG_EMPTY_CONTENT,
    MSG_JSON_DECODE_ERROR,
    MSG_HTTP_ERROR,
    MSG_TIMEOUT,
    MSG_NETWORK_ERROR,
    MSG_NO_CONNECTION,
    USER_AGENT_HEADER,
    CONNECTION_HEADER,
)
from functools import partial
import lxml.etree as ET

try:
    if urllib3.__version__.startswith("1."):
        from urllib3.util.ssl_ import create_urllib3_context
    else:
        from urllib3.util import create_urllib3_context
except ImportError:
    QMessageBox.critical(
        None,
        "Błąd biblioteki",
        "Wystąpił problem z wersją urllib3. "
        "Wtyczka może nie działać poprawnie.",
    )
    create_urllib3_context = None


class LegacySslAdapter(requests.adapters.HTTPAdapter):
    """Adapter dopuszczający stare połączenia SSL"""

    def init_poolmanager(self, *args, **kwargs):
        ctx = create_urllib3_context()
        ctx.options |= 0x4  # ssl.OP_LEGACY_SERVER_CONNECT
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        kwargs["ssl_context"] = ctx
        return super().init_poolmanager(*args, **kwargs)


class LayersUtils:
    @staticmethod
    def pointToCrs(point, project, dest_crs):
        """zamiana układu na wybrany układ"""
        crsDest = QgsCoordinateReferenceSystem(f"EPSG:{dest_crs}")
        xform = QgsCoordinateTransform(project.crs(), crsDest, project)
        return xform.transform(point)

    @staticmethod
    def layerToCrs(layer, dest_crs):
        """zamiana układu na 1992"""
        proc = processing.run(
            "native:reprojectlayer",
            {
                "INPUT": layer,
                "TARGET_CRS": QgsCoordinateReferenceSystem(f"EPSG:{dest_crs}"),
                "OUTPUT": "TEMPORARY_OUTPUT",
            },
        )
        return proc["OUTPUT"]

    @staticmethod
    def createPointsFromPointLayer(layer):
        points = []
        for feat in layer.getFeatures():
            geom = feat.geometry()
            if geom.isMultipart():
                mp = geom.asMultiPoint()
                points.extend(mp)
            else:
                points.append(geom.asPoint())
        return points

    @staticmethod
    def createPointsFromLineLayer(layer, density):
        points = []
        for feat in layer.getFeatures():
            geom = feat.geometry()
            if not geom or geom.isNull():
                continue
            densified_geom = geom.densifyByDistance(density)
            for point in densified_geom.vertices():
                if point not in points:
                    points.append(point)
        return points

    @staticmethod
    def createPointsFromPolygon(layer, density):
        punktyList = []

        for feat in layer.getFeatures():
            geom = feat.geometry()
            if not geom:
                continue
            bbox = geom.boundingBox()
            if bbox.width() <= density or bbox.height() <= density:
                punktyList.append(bbox.center())
            else:
                params = {
                    "TYPE": 0,
                    "EXTENT": bbox,
                    "HSPACING": density,
                    "VSPACING": density,
                    "HOVERLAY": 0,
                    "VOVERLAY": 0,
                    "CRS": QgsCoordinateReferenceSystem("EPSG:2180"),
                    "OUTPUT": "memory:TEMPORARY_OUTPUT",
                }
                proc = processing.run("qgis:creategrid", params)
                punkty = proc["OUTPUT"]

                for pointFeat in punkty.getFeatures():
                    point = pointFeat.geometry().asPoint()
                    if geom.contains(point):
                        punktyList.append(point)

                # dodanie werteksów poligonu
                # uproszczenie geometrii
                geom2 = geom.simplify(400 if density < 1000 else 800)
                for point in geom2.vertices():
                    punktyList.append(point)
        return punktyList

    @staticmethod
    def removeLayer(project, canvas, layer_id):
        layer = project.mapLayer(layer_id)
        if layer:
            project.removeMapLayer(layer_id)
            canvas.refresh()


class FilterUtils:
    @staticmethod
    def onlyNewest(data_file_list):
        """filtruje listę tylko do najnowszych plików według arkuszy"""
        updated_dict = {}
        for data_file in data_file_list:
            godlo = data_file.get("godlo")
            aktualnosc = data_file.get("aktualnosc")
            if godlo not in updated_dict or aktualnosc > updated_dict[
                godlo
            ].get("aktualnosc"):
                updated_dict[godlo] = data_file
        return list(updated_dict.values())

    @staticmethod
    def removeDuplicatesFromListOfDicts(
        dict_list: List[Dict[Any, Any]],
    ) -> List[Dict[Any, Any]]:
        seen = set()
        unique_dict_list = []
        for _dict in dict_list:
            fset = frozenset(_dict.items())
            if fset not in seen:
                seen.add(fset)
                unique_dict_list.append(_dict)
        return unique_dict_list


class FileUtils:
    @staticmethod
    def openFile(filename):
        """otwiera folder/plik niezależnie od systemu operacyjnego"""
        abs_path = os.path.abspath(filename)
        if not os.path.exists(abs_path):
            return

        if sys.platform == "win32":
            os.startfile(abs_path)  # nosec B606
        else:
            import subprocess  # nosec B404

            opener = "open" if sys.platform == "darwin" else "xdg-open"
            subprocess.Popen(
                [opener, abs_path],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )  # nosec B603

    @staticmethod
    def createReport(file_path, headers, obj_list, file_name_from_url=True):
        file_path = f"{file_path}_{datetime.datetime.now():%Y%m%d%H%M%S}.txt"
        if file_name_from_url:
            obj_list = [
                {**obj, "url": obj.get("url", "").split("/")[-1]}
                for obj in obj_list
            ]
        valid_headers = {
            header: key
            for header, key in headers.items()
            if any(key in obj for obj in obj_list)
        }
        with open(file_path, "w") as report_file:
            report_file.write(",".join(valid_headers.keys()) + "\n")
            for obj in obj_list:
                row = [str(obj.get(key, "")) for key in valid_headers.values()]
                report_file.write(",".join(row) + "\n")


class MessageUtils:
    @staticmethod
    def pushMessageBoxCritical(parent, title: str, message: str):
        msg_box = QMessageBox(parent)
        msg_box.setIcon(QMessageBox.Icon.Critical)
        msg_box.setWindowTitle(title)
        msg_box.setText(message)
        msg_box.setStandardButtons(QMessageBox.StandardButton.Ok)

        if hasattr(parent, "plugin_icon"):
            msg_box.setWindowIcon(QIcon(parent.plugin_icon))

        msg_box.exec()

    @staticmethod
    def pushMessageBoxInfo(parent, title, message):
        msg_box = QMessageBox(parent)
        msg_box.setIcon(QMessageBox.Icon.Information)
        msg_box.setWindowTitle(title)
        msg_box.setText(message)
        msg_box.setStandardButtons(QMessageBox.StandardButton.Ok)

        if hasattr(parent, "plugin_icon"):
            msg_box.setWindowIcon(QIcon(parent.plugin_icon))

        msg_box.exec()

    @staticmethod
    def pushMessageBoxYesNo(parent, title, message):
        msg_box = QMessageBox(parent)
        msg_box.setIcon(QMessageBox.Icon.Question)
        msg_box.setWindowTitle(title)
        msg_box.setText(message)
        msg_box.setStandardButtons(
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No
        )

        result = msg_box.exec()
        return result == QMessageBox.StandardButton.Yes

    @staticmethod
    def downloadNotifcation(parent, title, message):
        msg_box = QProgressDialog(parent)
        msg_box.setWindowTitle(title)
        msg_box.setLabelText(message)
        msg_box.setRange(0, 0)
        msg_box.setMinimumDuration(0)
        msg_box.setCancelButton(None)
        msg_box.setAutoClose(False)
        msg_box.setAutoReset(False)
        msg_box.setMinimumSize(420, 100)
        msg_box.resize(420, 100)
        msg_box.setWindowModality(Qt.WindowModality.ApplicationModal)
        msg_box.show()
        msg_box.raise_()
        msg_box.activateWindow()
        QCoreApplication.processEvents()
        return msg_box

    @staticmethod
    def pushMessage(iface, message: str) -> None:
        iface.messageBar().pushMessage(
            "Informacja", message, level=Qgis.MessageLevel.Info, duration=10
        )

    @staticmethod
    def pushSuccess(iface, message: str) -> None:
        iface.messageBar().pushMessage(
            "Sukces", message, level=Qgis.MessageLevel.Success, duration=0
        )

    @staticmethod
    def pushWarning(iface, message: str) -> None:
        iface.messageBar().pushMessage(
            "Ostrzeżenie",
            message,
            level=Qgis.MessageLevel.Warning,
            duration=10,
        )

    @staticmethod
    def pushLogInfo(message: str) -> None:
        QgsMessageLog.logMessage(
            message, tag=PLUGIN_NAME, level=Qgis.MessageLevel.Info
        )

    @staticmethod
    def pushLogWarning(message: str) -> None:
        QgsMessageLog.logMessage(
            message, tag=PLUGIN_NAME, level=Qgis.MessageLevel.Warning
        )

    @staticmethod
    def pushLogCritical(message: str) -> None:
        QgsMessageLog.logMessage(
            message, tag=PLUGIN_NAME, level=Qgis.MessageLevel.Critical
        )


class BackgroundTasks:
    """Uruchamia krótkie operacje (czysty Python, np. requests) w QgsTask."""

    def __init__(self):
        # referencje do uruchomionych zadań (id -> zadanie)
        self._tasks = {}
        self._next_task_id = 0

    def run(self, description, fetch_func, on_done):
        task_id = self._next_task_id
        self._next_task_id += 1
        task = QgsTask.fromFunction(
            description,
            self._runInThread,
            fetch_func,
            on_finished=partial(
                self._onTaskFinished, task_id, description, on_done
            ),
        )
        self._tasks[task_id] = task
        QgsApplication.taskManager().addTask(task)
        return task

    @staticmethod
    def _runInThread(task, fetch_func):
        # QgsTask.fromFunction przekazuje zadanie jako pierwszy argument
        return fetch_func()

    def _onTaskFinished(
        self, task_id, description, on_done, exception, result=None
    ):
        """Wywoływane przez QGIS w głównym wątku po zakończeniu zadania."""
        self._tasks.pop(task_id, None)
        if exception is not None:
            MessageUtils.pushLogWarning(
                f"{description}: {type(exception).__name__}: {exception}"
            )
            result = None
        try:
            on_done(result)
        except Exception as e:
            MessageUtils.pushLogWarning(
                f"{description} - błąd w obsłudze "
                f"wyniku: {type(e).__name__}: {e}"
            )

    def cancelAll(self):
        # referencje zostają w self._tasks do czasu wywołania _onTaskFinished
        for task in list(self._tasks.values()):
            task.cancel()


class NetworkUtils:
    def __init__(self):
        self.manager = QNetworkAccessManager()
        self.manager.setProxy(QgsNetworkAccessManager.instance().proxy())

        # zapytania asynchroniczne
        self._pending_replies = set()
        self._background = BackgroundTasks()
        self._cancelled = False

        # Wyciszenie ostrzeżeń o braku weryfikacji SSL (InsecureRequestWarning)
        urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

    def _handleReplyError(self, reply, url_str):
        """Centralna obsługa błędów sieciowych i HTTP"""

        error_code = reply.error()
        error_str = reply.errorString()

        status_attr = self._getAttributeEnum(NETWORK_ATTRS["HTTP_STATUS"])
        reason_attr = self._getAttributeEnum(NETWORK_ATTRS["HTTP_REASON"])
        timeout_err = self._getErrorEnum(ERR_TIMEOUT)

        http_status = reply.attribute(status_attr)
        http_reason = reply.attribute(reason_attr)

        if http_status and http_status >= HTTP_ERROR_THRESHOLD:
            return False, MSG_HTTP_ERROR.format(http_status, http_reason)

        if error_code == timeout_err:
            return False, MSG_TIMEOUT.format(url_str)

        return False, MSG_NETWORK_ERROR.format(error_str, url_str)

    def _hasErrorOccurred(self, reply):
        """Sprawdza czy wystąpił błąd w odpowiedzi"""
        no_error = self._getErrorEnum(ERR_NONE)
        return reply.error() != no_error

    def _getAttributeEnum(self, attr_name):
        """Pobiera atrybut QNetworkRequest"""
        if VersionUtils.isCompatibleQtVersion(QT_VERSION_STR, 6):
            if hasattr(QNetworkRequest, "Attribute"):
                val = getattr(QNetworkRequest.Attribute, attr_name, None)
                if val is not None:
                    return val
        return getattr(QNetworkRequest, attr_name, None)

    def _getErrorEnum(self, attr_name):
        """Pobiera kod błędu QNetworkReply"""
        if VersionUtils.isCompatibleQtVersion(QT_VERSION_STR, 6):
            if hasattr(QNetworkReply, "NetworkError"):
                val = getattr(QNetworkReply.NetworkError, attr_name, None)
                if val is not None:
                    return val
        return getattr(QNetworkReply, attr_name, None)

    def _setAttributes(self, request, timeout_ms):
        """Ustawia atrybuty zapytania"""
        redirect_attr = self._getAttributeEnum(NETWORK_ATTRS["REDIRECT"])
        if redirect_attr is not None:
            redirect_policy_class = getattr(
                QNetworkRequest, REDIRECT_POLICY_NAME, QNetworkRequest
            )
            redirect_policy = getattr(
                redirect_policy_class,
                REDIRECT_POLICY_NO_LESS_SAFE,
                DEFAULT_REDIRECT_POLICY,
            )
            request.setAttribute(redirect_attr, redirect_policy)

        timeout_attr = self._getAttributeEnum(NETWORK_ATTRS["TIMEOUT"])
        if timeout_attr is not None:
            request.setAttribute(timeout_attr, timeout_ms)

    def fetchContent(self, url, params=None, timeout_ms=TIMEOUT_MS):
        q_url = QUrl(url)
        if params:
            query = QUrlQuery()
            for key, value in params.items():
                query.addQueryItem(str(key), str(value))
            q_url.setQuery(query)

        request = QNetworkRequest(q_url)
        self._setAttributes(request, timeout_ms)

        blocking_request = QgsBlockingNetworkRequest()
        error_code = blocking_request.get(request)
        reply_content = blocking_request.reply()

        # Fallback: każda nieudana próba Qt skutkuje próbą przez requests
        if error_code != QgsBlockingNetworkRequest.ErrorCode.NoError:
            return self._fetchContentWithRequests(url, params, timeout_ms)

        raw_data = reply_content.content()
        if len(raw_data) == 0:
            return False, MSG_EMPTY_CONTENT.format(url)

        try:
            data = bytes(raw_data).decode(DEFAULT_ENCODING)
            return True, data
        except UnicodeDecodeError:
            return True, f"BinaryData: {len(raw_data)} bytes"

    def fetchContentAsync(
        self, url, on_done, params=None, timeout_ms=TIMEOUT_MS
    ):
        """
        Pobiera treść BEZ blokowania QGIS;
        wynik `on_done((is_success, result))`.
        """
        q_url = QUrl(url)
        if params:
            query = QUrlQuery()
            for key, value in params.items():
                query.addQueryItem(str(key), str(value))
            q_url.setQuery(query)

        request = QNetworkRequest(q_url)
        self._setAttributes(request, timeout_ms)

        reply = QgsNetworkAccessManager.instance().get(request)
        timeout_timer = QTimer()
        timeout_timer.setSingleShot(True)
        timeout_timer.timeout.connect(reply.abort)
        timeout_timer.start(timeout_ms)
        self._pending_replies.add(reply)
        # partial trzyma też referencję do
        # timera, dopóki odpowiedź nie przyjdzie
        reply.finished.connect(
            partial(
                self._onAsyncReplyFinished,
                reply,
                timeout_timer,
                url,
                params,
                timeout_ms,
                on_done,
            )
        )

    def _onAsyncReplyFinished(
        self, reply, timeout_timer, url, params, timeout_ms, on_done
    ):
        timeout_timer.stop()
        self._pending_replies.discard(reply)
        has_error = self._hasErrorOccurred(reply)
        error_str = reply.errorString()
        raw_data = b"" if has_error else reply.readAll().data()
        reply.deleteLater()

        if self._cancelled:
            return

        if has_error:
            MessageUtils.pushLogWarning(
                f"Qt: {error_str} ({url}) - próba przez requests"
            )
            self._background.run(
                f"Pobieranie (requests): {url}",
                partial(
                    self._fetchContentWithRequests, url, params, timeout_ms
                ),
                partial(self._onRequestsFallbackFinished, url, on_done),
            )
            return

        if len(raw_data) == 0:
            on_done((False, MSG_EMPTY_CONTENT.format(url)))
            return
        try:
            on_done((True, raw_data.decode(DEFAULT_ENCODING)))
        except UnicodeDecodeError:
            on_done((True, f"BinaryData: {len(raw_data)} bytes"))

    def _onRequestsFallbackFinished(self, url, on_done, result):
        if self._cancelled:
            return
        if result is None:
            # zadanie przerwane wyjątkiem - szczegóły zalogował BackgroundTasks
            on_done(
                (False, MSG_NETWORK_ERROR.format("zadanie przerwane", url))
            )
            return
        on_done(result)

    def cancelAsync(self):
        """
        Przerywa zapytania asynchroniczne;
        ich callbacki nie zostaną wywołane.
        """
        self._cancelled = True
        for reply in list(self._pending_replies):
            reply.abort()
        self._background.cancelAll()

    def fetchJson(self, url, params=None, timeout_ms=TIMEOUT_MS):
        is_success, result = self.fetchContent(url, params, timeout_ms)
        if not is_success:
            return False, result
        try:
            return True, json.loads(result)
        except json.JSONDecodeError as e:
            return False, MSG_JSON_DECODE_ERROR.format(str(e))

    def downloadFile(self, url, dest_path, obj=None, timeout_ms=TIMEOUT_MS):
        request = QNetworkRequest(QUrl(url))
        self._setAttributes(request, timeout_ms)

        dest_dir = os.path.dirname(dest_path)
        if dest_dir:
            os.makedirs(dest_dir, exist_ok=True)

        event_loop = QEventLoop()
        reply = self.manager.get(request)
        try:
            with open(dest_path, "wb") as f:
                reply.readyRead.connect(
                    partial(self._handleReadyRead, reply, f)
                )
                reply.finished.connect(event_loop.quit)

                self._loopForCancel(obj, reply, event_loop)

                if reply.bytesAvailable() > 0:
                    f.write(reply.readAll().data())
        except IOError as e:
            return False, MSG_FILE_WRITE_ERROR.format(str(e))

        status, message = self._finilizeDownload(reply, url)

        # Fallback: każda nieudana próba Qt skutkuje próbą przez requests
        if not status:
            return self._downloadFileWithRequests(
                url, dest_path, obj, timeout_ms
            )

        return status, message

    def _handleReadyRead(self, reply, file):
        if reply.bytesAvailable() > 0:
            file.write(reply.readAll().data())

    def _loopForCancel(self, obj, reply, event_loop):
        cancel_timer = QTimer()
        cancel_timer.timeout.connect(
            lambda: reply.abort() if (obj and obj.isCanceled()) else None
        )
        cancel_timer.start(CANCEL_CHECK_MS)

        event_loop.exec()

        cancel_timer.stop()

    def _finilizeDownload(self, reply, url):
        if self._hasErrorOccurred(reply):
            canceled_error = self._getErrorEnum(ERR_CANCELED)
            if reply.error() == canceled_error:
                reply.deleteLater()
                return False, MSG_DOWNLOAD_CANCELED

            error_res = self._handleReplyError(reply, url)
            reply.deleteLater()
            return error_res

        reply.deleteLater()
        return True, True

    # Fallback do requests

    def _getSessionWithLegacySsl(self):
        """Tworzy sesję requests dopuszczającą
        stare połączenia SSL (legacy renegotiation)"""
        session = requests.Session()
        session.mount("https://", LegacySslAdapter())

        session.headers.update(
            {
                "User-Agent": USER_AGENT_HEADER,
                "Connection": CONNECTION_HEADER,
            }
        )

        # Przekazanie proxy z QGIS
        proxy = self.manager.proxy()
        if proxy.hostName():
            proxy_url = (
                f"http://{proxy.user()}:{proxy.password()}@"
                f"{proxy.hostName()}:{proxy.port()}"
                if proxy.user()
                else f"http://{proxy.hostName()}:{proxy.port()}"
            )
            session.proxies = {"http": proxy_url, "https": proxy_url}

        return session

    def _downloadFileWithRequests(
        self, url, dest_path, obj=None, timeout_ms=TIMEOUT_MS
    ):
        try:
            response = self._requestsGet(
                url, timeout_ms=timeout_ms, stream=True
            )

            response.raise_for_status()

            with open(dest_path, "wb") as f:
                for chunk in response.iter_content(8192):
                    if obj and obj.isCanceled():
                        return False, MSG_DOWNLOAD_CANCELED

                    if chunk:
                        f.write(chunk)

            return True, True

        except Exception as e:
            return self._handleRequestsError(e)

    def _fetchContentWithRequests(
        self, url, params=None, timeout_ms=TIMEOUT_MS
    ):
        try:
            response = self._requestsGet(
                url, params=params, timeout_ms=timeout_ms
            )

            response.raise_for_status()
            return True, response.text

        except Exception as e:
            return self._handleRequestsError(e)

    def _requestsGet(
        self, url, params=None, timeout_ms=TIMEOUT_MS, stream=False
    ):
        timeout_s = timeout_ms / 1000.0
        session = self._getSessionWithLegacySsl()

        response = session.get(
            url, params=params, timeout=timeout_s, stream=stream, verify=False
        )

        return response

    def _handleRequestsError(self, e):

        if isinstance(e, requests.exceptions.Timeout):
            return False, "Timeout (requests)"

        if isinstance(e, requests.exceptions.SSLError):
            return False, f"Błąd SSL: {str(e)}"

        if isinstance(e, requests.exceptions.ConnectionError):
            return False, f"Błąd połączenia: {str(e)}"

        if isinstance(e, requests.exceptions.ChunkedEncodingError):
            return False, f"Przerwane pobieranie: {str(e)}"

        if isinstance(e, OSError):
            return False, f"Błąd systemu plików: {str(e)}"

        return False, f"Nieoczekiwany błąd requests: {str(e)}"


class ServiceAPI:
    def __init__(self, parent=None):
        if parent:
            self.iface = parent.iface
        else:
            self.iface = None
        self.network_utils = NetworkUtils()

    def getRequest(self, params, url):
        attempt = 0
        while attempt <= MAX_ATTEMPTS:
            attempt += 1
            is_success, result = self.network_utils.fetchContent(
                url, params=params, timeout_ms=TIMEOUT_MS * 2
            )
            if is_success:
                return True, result
            time.sleep(2)
        return False, "Nieudana próba połączenia"

    def retreiveFile(self, url, destFolder, obj):
        file_name = url.split("/")[-1]
        if "?" in file_name:
            file_name = (file_name.split("?")[-1].replace("=", "_")) + ".zip"

        if "Budynki3D" in url:
            if "LOD1" in url:
                file_name = f"Budynki_3D_LOD1_{file_name}"
            elif "LOD2" in url:
                file_name = f"Budynki_3D_LOD2_{file_name}"

            if len(url.split("/")) == 9:
                file_name = url.split("/")[6] + "_" + file_name

        elif "PRG" in url:
            file_name = f"PRG_{file_name}"
        elif "bdot10k" in url and "Archiwum" not in url:
            file_name = f"bdot10k_{file_name}"
        elif "Archiwum" in url and "bdot10k" in url:
            file_name = (
                "archiwalne_bdot10k_" + url.split("/")[5] + "_" + file_name
            )
        elif "bdoo" in url:
            file_name = "bdoo_" + "rok" + url.split("/")[4] + "_" + file_name
        elif "ZestawieniaZbiorczeEGiB" in url:
            file_name = (
                "ZestawieniaZbiorczeEGiB_"
                + "rok"
                + url.split("/")[4]
                + "_"
                + file_name
            )
        elif "osnowa" in url:
            file_name = f"podstawowa_osnowa_{file_name}"

        path = os.path.join(destFolder, file_name)
        self.cleanupFile(path)

        is_success, result = self.network_utils.downloadFile(
            url, path, obj=obj
        )
        if is_success:
            # folder otwieramy raz na zadanie - po pierwszym pobranym pliku
            if obj is None:
                FileUtils.openFile(destFolder)
            elif not getattr(obj, "folder_opened", False):
                FileUtils.openFile(destFolder)
                obj.folder_opened = True
            return True, True
        self.cleanupFile(path)
        return False, result

    def getAllLayers(self, url, service="WMS"):
        # Poprawne parametry GetCapabilities
        params = {
            "SERVICE": service,
            "REQUEST": "GetCapabilities",
            "VERSION": "1.3.0",
        }

        ok, payload = self.getRequest(params, url)
        if not ok or not payload:
            return []

        # Parsowanie XML
        parser = ET.XMLParser(recover=True)
        try:
            root = ET.fromstring(
                payload.encode(DEFAULT_ENCODING), parser=parser
            )
        except Exception:
            # gdyby serwer odesłał już bytes w UTF-8
            root = ET.fromstring(payload, parser=parser)

        # Obsługa przestrzeni nazw (lub jej braku)
        #    lxml: root.nsmap może mieć None dla domyślnego ns
        ns_uri = None
        try:
            ns_uri = root.nsmap.get(
                None
            )  # domyślna przestrzeń nazw, np. 'http://www.opengis.net/wms'
        except AttributeError:
            ns_uri = None  # brak nsmap -> brak przestrzeni nazw

        layers = []

        if ns_uri:
            # XPath: tylko 'Layer' mające 'Name' -> bierzemy 'Layer/Name'
            ns = {"wms": ns_uri}
            names = root.xpath(
                ".//wms:Capability//wms:Layer[wms:Name]/wms:Name",
                namespaces=ns,
            )
            layers = [el.text for el in names if el is not None and el.text]
        else:
            # Bez przestrzeni nazw – klasyczne ścieżki
            for layer in root.findall(".//Layer"):
                name_el = layer.find("Name")
                if name_el is not None and name_el.text:
                    layers.append(name_el.text)

        # zwróć tylko unikalne nazwy w kolejności wystąpienia
        seen = set()
        unique_layers = []
        for n in layers:
            if n not in seen:
                seen.add(n)
                unique_layers.append(n)

        return unique_layers

    def checkInternetConnection(self):
        # próba połączenia z serwerem np. gugik
        is_success, _ = self.network_utils.fetchContent(
            ULDK_URL, timeout_ms=TIMEOUT_MS
        )
        if not is_success and self.iface:
            MessageUtils.pushWarning(self.iface, MSG_NO_CONNECTION)
        return is_success

    def checkInternetConnectionAsync(self, on_done):
        """
        Jak checkInternetConnection, ale
        bez blokowania; wynik `on_done(is_connected)`.
        """
        self.network_utils.fetchContentAsync(
            ULDK_URL,
            partial(self._onInternetChecked, on_done),
            timeout_ms=TIMEOUT_MS,
        )

    @staticmethod
    def _onInternetChecked(on_done, fetch_result):
        is_success, _ = fetch_result
        on_done(is_success)

    def cleanupFile(self, path):
        if os.path.exists(path):
            try:
                os.remove(path)
            except PermissionError:
                MessageUtils.pushLogWarning(
                    f"Nie udało się usunąć pliku {path} - "
                    "plik jest używany przez inny proces"
                )
            except OSError as e:
                MessageUtils.pushLogWarning(
                    f"Błąd podczas usuwania pliku {path}: {e}"
                )


class ParsingUtils:
    @staticmethod
    def getSafelyFloat(value):
        """
        Konwertuje wartość na float,
        obsługując przecinki i jednostki (np. '1.00 m').
        """
        if value is None:
            return 0.0

        if isinstance(value, (int, float)):
            return float(value)

        if not isinstance(value, str):
            return 0.0

        val_clean = value.replace(",", ".")

        try:
            parts = val_clean.split()
            if not parts:
                return 0.0
            val_numeric_candidate = parts[0]
        except IndexError:
            MessageUtils.pushLogWarning(
                f"Błąd konwersji wartości na float: {value}"
            )
            return 0.0
        try:
            return float(val_numeric_candidate)
        except ValueError:
            MessageUtils.pushLogWarning(
                f"Błąd konwersji wartości na float: {value}"
            )
            return 0.0
        except TypeError:
            MessageUtils.pushLogWarning(
                f"Błąd konwersji wartości na float: {value}"
            )
            return 0.0


class VersionUtils:
    @staticmethod
    def isCompatibleQtVersion(cur_version, tar_version):
        return cur_version.startswith(QT_VER[tar_version])


class ThemeUtils:
    """
    Wspólne dla okien wtyczki (główny dock, okno
    wyboru branży QGIS Feed): motyw jasny/ciemny i logo.
    """

    PLUGIN_DIR = os.path.dirname(__file__)

    @staticmethod
    def isDarkTheme():
        """Ciemny motyw QGIS (np. Night Mapping) albo ciemna paleta systemu."""
        # domyślnie - gdy QGIS nie poda nazwy motywu albo wystąpi wyjątek
        name = ""
        try:
            theme_name = (QgsApplication.themeName() or "").lower()
            if theme_name:
                name = theme_name
        except AttributeError as e:
            MessageUtils.pushLogCritical(
                f"Atrybut motywu jest niedostępny (AttributeError): {e}"
            )
        except RuntimeError as e:
            MessageUtils.pushLogCritical(
                "Aplikacja QGIS nie jest w pełni zainicjalizowana "
                f"(RuntimeError): {e}"
            )
        except TypeError as e:
            MessageUtils.pushLogCritical(
                "Nieoczekiwany typ danych przy pobieraniu motywu "
                f"(TypeError): {e}"
            )
        except Exception as e:
            MessageUtils.pushLogCritical(f"Nieoczekiwany błąd: {e}")

        if "night" in name or "dark" in name:
            return True
        return (
            QgsApplication.palette()
            .color(QPalette.ColorRole.Window)
            .lightness()
            < 128
        )

    @staticmethod
    def repolishAll(window):
        """
        Pełne przeliczenie stylu okna i wszystkich jego widgetów
        (po zmianie właściwości "theme").
        Widgety mogły zostać ostylowane, zanim okno dostało tę właściwość
        (setStyleSheet sam tego nie robi przed show()).
        """
        for widget in [window] + window.findChildren(QWidget):
            widget.style().unpolish(widget)
            widget.style().polish(widget)
            widget.update()

    @staticmethod
    def setLogo(label, filename, height):
        """
        Wstawia logo z images/ do etykiety, w skali
        ekranu (bez rozpikselowania przy 125-150%).
        """
        pix = QPixmap(os.path.join(ThemeUtils.PLUGIN_DIR, "images", filename))
        if pix.isNull():
            return
        dpr = label.devicePixelRatioF()
        pix = pix.scaledToHeight(
            int(height * dpr), Qt.TransformationMode.SmoothTransformation
        )
        pix.setDevicePixelRatio(dpr)
        label.setScaledContents(False)
        label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        label.setPixmap(pix)
