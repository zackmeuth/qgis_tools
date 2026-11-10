"""
DEM Fetcher (STAC Tiles).

Alternative to "The DEM Fetcher.py" that avoids the ImageServer
exportImage 4000 x 4000 pixel limit.  It searches the public KYAPED STAC
catalog for the 2 ft DEM COGs that intersect the buffered AOI, downloads
those tiles, builds a VRT, and clips the result back to the buffered AOI
extent as a single GeoTIFF.

The algorithm is registered as ``dem_fetcher_stac``.  The original
``dem_fetcher`` script is untouched, so existing models (for example
Generate Plant Tool Topo.model3) keep working until they are switched to
this step.
"""

import json
import os
import shutil
import tempfile
import time
import urllib.parse

from qgis import processing
from qgis.PyQt.QtCore import QUrl
from qgis.PyQt.QtNetwork import QNetworkRequest
from qgis.core import (
    QgsBlockingNetworkRequest,
    QgsCoordinateReferenceSystem,
    QgsCoordinateTransform,
    QgsGeometry,
    QgsJsonUtils,
    QgsProcessingAlgorithm,
    QgsProcessingException,
    QgsProcessingParameterBoolean,
    QgsProcessingParameterFeatureSource,
    QgsProcessingParameterFile,
    QgsProcessingParameterNumber,
    QgsProcessingParameterRasterDestination,
    QgsProcessingParameterString,
    QgsRectangle,
)

STAC_DEFAULT = "https://spved5ihrl.execute-api.us-west-2.amazonaws.com"
COLLECTION_DEFAULT = "dem-phase2"

# Safety valve for a wrong CRS or a county-sized AOI.  A site-scale AOI
# needs a handful of 5,000 ft tiles.
MAX_TILES = 200

# S3-only tiles absent from the STAC catalog because their CRS tag was
# malformed at ingest.  The pixel grid is valid, so download the tile and
# rewrite only the CRS tag to EPSG:3089.  Bboxes are in EPSG:3089 feet.
PATCH_TILES = {
    "N118E128_2020_DEM_Phase2_cog.tif": {
        "url": (
            "https://kyfromabove.s3.us-west-2.amazonaws.com/elevation/"
            "DEM/Phase2/N118E128_2020_DEM_Phase2_cog.tif"
        ),
        "fix_crs": "EPSG:3089",
        # The tile's upper-left origin is (4415000, 3775000); it covers
        # 4415000-4420000 x 3770000-3775000 in EPSG:3089 feet.
        "bbox_3089": (4415000.0, 3770000.0, 4420000.0, 3775000.0),
    },
}


def _fetch_json(url, feedback):
    """GET a JSON document through the QGIS network stack (honours proxies)."""
    last_error = None
    for attempt in range(1, 4):
        if feedback.isCanceled():
            raise QgsProcessingException("Cancelled.")
        request = QgsBlockingNetworkRequest()
        error = request.get(QNetworkRequest(QUrl(url)))
        if error == 0:
            reply = request.reply()
            if reply.error() == 0:
                try:
                    return json.loads(bytes(reply.content()).decode("utf-8"))
                except Exception as exc:  # malformed JSON
                    last_error = exc
            else:
                last_error = "network error {}".format(reply.error())
        else:
            last_error = "request error {}".format(error)

        feedback.pushWarning(
            "STAC request attempt {}/3 failed: {}".format(attempt, last_error)
        )
        if attempt < 3:
            time.sleep(2 * attempt)

    raise QgsProcessingException("STAC request failed: {}".format(last_error))


def _stac_items(base_url, collection, bbox, feedback):
    """Return every STAC item intersecting a WGS84 bbox, following next links."""
    query = urllib.parse.urlencode({"bbox": bbox, "limit": 100})
    url = "{}/collections/{}/items?{}".format(
        base_url.rstrip("/"), collection, query
    )

    items = []
    seen_ids = set()
    pages = 0
    while url:
        pages += 1
        if feedback.isCanceled():
            raise QgsProcessingException("Cancelled.")
        if pages > 50:
            raise QgsProcessingException(
                "STAC paging exceeded 50 pages; the AOI is too large for this tool."
            )

        data = _fetch_json(url, feedback)
        for item in data.get("features", []):
            item_id = item.get("id")
            if not item_id or item_id in seen_ids:
                continue
            seen_ids.add(item_id)
            items.append(item)

        if len(items) > MAX_TILES:
            raise QgsProcessingException(
                "STAC returned more than {} tiles. The AOI is too large for "
                "this tool, or its coordinate reference system is wrong.".format(
                    MAX_TILES
                )
            )

        url = None
        for link in data.get("links", []):
            if link.get("rel") == "next" and link.get("href"):
                url = link["href"]
                break

    return items


def _item_geometry(item):
    """Axis-aligned item footprint (WGS84), used for the AOI filter."""
    bbox = item.get("bbox")
    if bbox and len(bbox) >= 4:
        return QgsGeometry.fromRect(
            QgsRectangle(
                float(bbox[0]), float(bbox[1]), float(bbox[2]), float(bbox[3])
            )
        )

    geometry = item.get("geometry")
    if not geometry:
        return None
    try:
        geom = QgsJsonUtils.geometryFromGeoJson(json.dumps(geometry))
        if geom and not geom.isEmpty():
            return geom
    except Exception:
        pass
    return None


def _filter_items(items, aoi_4326, feedback):
    """Drop bbox-search hits whose footprint misses the buffered AOI."""
    kept = []
    dropped = 0
    for item in items:
        geom = _item_geometry(item)
        if geom is None or geom.intersects(aoi_4326):
            kept.append(item)
        else:
            dropped += 1

    if dropped:
        feedback.pushInfo(
            "AOI filter: dropped {} tile(s) outside the buffered AOI".format(dropped)
        )
    return kept


def _dedupe_items(items):
    """Keep one item per projected footprint, preferring the newest capture."""
    by_footprint = {}
    order = []
    for item in items:
        props = item.get("properties", {}) or {}
        proj_bbox = props.get("proj:bbox")
        if proj_bbox and len(proj_bbox) == 4:
            key = tuple(round(float(value), 1) for value in proj_bbox)
        else:
            key = ("id", item.get("id"))

        stamp = props.get("datetime") or props.get("start_datetime") or ""
        if key not in by_footprint:
            by_footprint[key] = item
            order.append(key)
        else:
            old = by_footprint[key].get("properties", {}) or {}
            old_stamp = old.get("datetime") or old.get("start_datetime") or ""
            if stamp > old_stamp:
                by_footprint[key] = item

    return [by_footprint[key] for key in order]


def _download_tile(url, dest, context, feedback):
    """Download one tile via the native QGIS downloader, with retries."""
    part = dest + ".part"
    for attempt in range(1, 4):
        if feedback.isCanceled():
            raise QgsProcessingException("Cancelled.")
        if os.path.exists(part):
            try:
                os.remove(part)
            except OSError:
                pass

        try:
            processing.run(
                "native:filedownloader",
                {"URL": url, "OUTPUT": part},
                context=context,
                feedback=feedback,
            )
            if feedback.isCanceled():
                raise QgsProcessingException("Cancelled.")
            if os.path.exists(part) and os.path.getsize(part) > 0:
                os.replace(part, dest)
                return os.path.getsize(dest)
        except Exception as exc:
            if feedback.isCanceled():
                raise QgsProcessingException("Cancelled.") from exc
            feedback.pushWarning(
                "Tile download attempt {}/3 failed for {}: {}".format(
                    attempt, os.path.basename(dest), exc
                )
            )

        if attempt < 3:
            time.sleep(2 * attempt)

    if os.path.exists(part):
        try:
            os.remove(part)
        except OSError:
            pass
    return None


def _fix_tile_crs(tile_path, crs_code, context, feedback):
    """Rewrite a tile's CRS tag in place without touching the pixel grid."""
    try:
        from osgeo import gdal, osr

        dataset = gdal.OpenEx(
            tile_path,
            gdal.GA_Update,
            open_options=["IGNORE_COG_LAYOUT_BREAK=YES"],
        )
        if dataset is None:
            raise QgsProcessingException(
                "GDAL could not open the patch tile for a CRS fix: {}".format(
                    tile_path
                )
            )
        spatial_ref = osr.SpatialReference()
        spatial_ref.SetFromUserInput(crs_code)
        dataset.SetSpatialRef(spatial_ref)
        dataset = None
        return
    except ImportError:
        feedback.pushWarning(
            "osgeo.gdal is unavailable; using gdal:assignprojection instead."
        )

    # gdal:assignprojection edits its input in place and has no OUTPUT.
    processing.run(
        "gdal:assignprojection",
        {"INPUT": tile_path, "CRS": crs_code},
        context=context,
        feedback=feedback,
    )


def _drop_layers_under(context, directories):
    """Remove temporary layers sourced from directories we are about to delete.

    GDAL keeps the VRT dataset open through the context's temporary layer
    store.  Removing the layer first lets us delete the VRT without GDAL
    logging a spurious "Failed to open ... to write" error.
    """
    if context is None:
        return
    try:
        store = context.temporaryLayerStore()
    except Exception:
        return
    if store is None:
        return

    roots = [os.path.abspath(directory) for directory in directories]
    for layer_id, layer in list(store.mapLayers().items()):
        try:
            source = layer.source().split("|", 1)[0]
        except Exception:
            continue
        if not source:
            continue
        path = os.path.abspath(source)
        if any(path == root or path.startswith(root + os.sep) for root in roots):
            store.removeMapLayer(layer_id)


class DemFetcherStac(QgsProcessingAlgorithm):
    INPUT_AOI = "INPUT_AOI"
    BUFFER_DIST = "BUFFER_DIST"
    STAC_URL = "STAC_URL"
    COLLECTION = "COLLECTION"
    CACHE_DIR = "CACHE_DIR"
    FORCE = "FORCE"
    OUTPUT_RAW = "OUTPUT_RAW"

    def name(self):
        return "dem_fetcher_stac"

    def displayName(self):
        return "DEM Fetcher (STAC Tiles)"

    def group(self):
        return "Site Assessment Tools"

    def groupId(self):
        return "site_assessment_tools"

    def shortHelpString(self):
        return (
            "Downloads the KYAPED 2 ft DEM COGs that intersect the buffered "
            "AOI from the public STAC catalog, mosaics them, and clips the "
            "result to the buffered AOI extent as a single GeoTIFF.  Unlike "
            "the ImageServer exportImage version, this has no 4000 x 4000 "
            "pixel limit.\n\n"
            "Each tile covers 5,000 ft, so even a small AOI downloads at "
            "least one full tile.  Set an optional tile cache folder to "
            "reuse downloads between runs."
        )

    def createInstance(self):
        return DemFetcherStac()

    def initAlgorithm(self, config=None):
        self.addParameter(
            QgsProcessingParameterFeatureSource(
                self.INPUT_AOI, "Area of Interest (AOI) Polygon"
            )
        )
        self.addParameter(
            QgsProcessingParameterNumber(
                self.BUFFER_DIST,
                "Buffer Distance (Feet)",
                defaultValue=50,
                minValue=0,
            )
        )
        self.addParameter(
            QgsProcessingParameterString(
                self.STAC_URL, "STAC API URL", defaultValue=STAC_DEFAULT
            )
        )
        self.addParameter(
            QgsProcessingParameterString(
                self.COLLECTION,
                "STAC Collection",
                defaultValue=COLLECTION_DEFAULT,
            )
        )
        self.addParameter(
            QgsProcessingParameterFile(
                self.CACHE_DIR,
                "Tile Cache Folder (optional, blank = temporary)",
                behavior=QgsProcessingParameterFile.Folder,
                defaultValue="",
                optional=True,
            )
        )
        self.addParameter(
            QgsProcessingParameterBoolean(
                self.FORCE, "Redownload cached tiles", defaultValue=False
            )
        )
        self.addParameter(
            QgsProcessingParameterRasterDestination(
                self.OUTPUT_RAW, "Output DEM GeoTIFF"
            )
        )

    def _prepare_aoi(self, aoi_source, buffer_ft, context, feedback):
        """Union the AOI, buffer it in EPSG:3089 feet, and return both CRSs."""
        if aoi_source is None:
            raise QgsProcessingException("No AOI layer was supplied.")

        source_crs = aoi_source.sourceCrs()
        if not source_crs.isValid():
            raise QgsProcessingException("The AOI layer has no valid CRS.")

        geometries = []
        for feature in aoi_source.getFeatures():
            if feedback.isCanceled():
                raise QgsProcessingException("Cancelled.")
            geometry = feature.geometry()
            if geometry and not geometry.isEmpty():
                geometries.append(QgsGeometry(geometry))

        if not geometries:
            raise QgsProcessingException(
                "The AOI layer contains no polygon features."
            )

        if len(geometries) == 1:
            aoi_3089 = geometries[0]
        else:
            aoi_3089 = QgsGeometry.unaryUnion(geometries)
            if aoi_3089 is None or aoi_3089.isEmpty():
                raise QgsProcessingException(
                    "Could not union the AOI features into one polygon."
                )

        crs_3089 = QgsCoordinateReferenceSystem("EPSG:3089")
        if source_crs != crs_3089:
            transform = QgsCoordinateTransform(
                source_crs, crs_3089, context.transformContext()
            )
            aoi_3089.transform(transform)

        if buffer_ft > 0:
            buffered_3089 = aoi_3089.buffer(buffer_ft, 12)
        else:
            buffered_3089 = QgsGeometry(aoi_3089)

        if buffered_3089 is None or buffered_3089.isEmpty():
            raise QgsProcessingException(
                "Buffering the AOI produced an empty geometry."
            )

        crs_4326 = QgsCoordinateReferenceSystem("EPSG:4326")
        transform_back = QgsCoordinateTransform(
            crs_3089, crs_4326, context.transformContext()
        )
        aoi_4326 = QgsGeometry(buffered_3089)
        aoi_4326.transform(transform_back)
        if aoi_4326.isEmpty():
            raise QgsProcessingException(
                "Could not transform the buffered AOI to EPSG:4326."
            )

        return buffered_3089, aoi_4326

    def processAlgorithm(self, parameters, context, feedback):
        aoi_source = self.parameterAsSource(parameters, self.INPUT_AOI, context)
        buffer_ft = self.parameterAsDouble(
            parameters, self.BUFFER_DIST, context
        )
        stac_url = self.parameterAsString(
            parameters, self.STAC_URL, context
        ).strip()
        collection = self.parameterAsString(
            parameters, self.COLLECTION, context
        ).strip()
        cache_param = self.parameterAsString(
            parameters, self.CACHE_DIR, context
        ).strip()
        force = self.parameterAsBool(parameters, self.FORCE, context)
        output_path = self.parameterAsOutputLayer(
            parameters, self.OUTPUT_RAW, context
        )

        if not stac_url:
            raise QgsProcessingException("The STAC API URL is empty.")
        if not collection:
            raise QgsProcessingException("The STAC collection is empty.")
        if buffer_ft < 0:
            raise QgsProcessingException("Buffer distance cannot be negative.")
        if not output_path:
            raise QgsProcessingException("No output path was supplied.")

        temporary_cache = None
        vrt_dir = None
        try:
            if cache_param:
                cache_dir = os.path.abspath(os.path.expanduser(cache_param))
            else:
                temporary_cache = tempfile.mkdtemp(prefix="qgis_dem_stac_")
                cache_dir = temporary_cache
            os.makedirs(cache_dir, exist_ok=True)
            vrt_dir = tempfile.mkdtemp(prefix="_vrt_", dir=cache_dir)

            # The destination normally arrives as .tif, but be explicit so
            # GDAL does not infer an unexpected output format.
            root, extension = os.path.splitext(output_path)
            if extension.lower() not in (".tif", ".tiff"):
                output_path = (root or output_path) + ".tif"
            output_dir = os.path.dirname(os.path.abspath(output_path))
            if output_dir:
                os.makedirs(output_dir, exist_ok=True)

            buffered_3089, aoi_4326 = self._prepare_aoi(
                aoi_source, buffer_ft, context, feedback
            )

            rect = buffered_3089.boundingBox()
            xmin = rect.xMinimum()
            ymin = rect.yMinimum()
            xmax = rect.xMaximum()
            ymax = rect.yMaximum()

            bbox_4326 = aoi_4326.boundingBox()
            stac_bbox = "{:.6f},{:.6f},{:.6f},{:.6f}".format(
                bbox_4326.xMinimum(),
                bbox_4326.yMinimum(),
                bbox_4326.xMaximum(),
                bbox_4326.yMaximum(),
            )

            feedback.pushInfo(
                "Buffered AOI extent (EPSG:3089): "
                "{:.2f}, {:.2f}, {:.2f}, {:.2f}".format(
                    xmin, ymin, xmax, ymax
                )
            )
            feedback.pushInfo(
                "STAC search bbox (EPSG:4326): {}".format(stac_bbox)
            )

            feedback.setProgress(5)
            items = _stac_items(stac_url, collection, stac_bbox, feedback)
            feedback.pushInfo(
                "STAC returned {} tile(s) before AOI filtering.".format(
                    len(items)
                )
            )

            items = _filter_items(items, aoi_4326, feedback)
            items = _dedupe_items(items)
            items.sort(key=lambda item: item.get("id", ""))

            patch_work = []
            for tile_id, patch in PATCH_TILES.items():
                patch_geom = QgsGeometry.fromRect(
                    QgsRectangle(*patch["bbox_3089"])
                )
                if patch_geom.intersects(buffered_3089):
                    patch_work.append((tile_id, patch))

            if not items and not patch_work:
                raise QgsProcessingException(
                    "No KYAPED DEM tiles intersect the buffered AOI. Check "
                    "that the AOI is in Kentucky and has a valid CRS."
                )
            feedback.pushInfo(
                "{} STAC tile(s) intersect the buffered AOI.".format(len(items))
            )

            tile_paths = []
            total = len(items) + len(patch_work)
            feedback.pushInfo("Downloading {} tile(s)...".format(total))
            done = 0

            for item in items:
                if feedback.isCanceled():
                    raise QgsProcessingException("Cancelled.")

                tile_id = os.path.basename(item.get("id") or "")
                if not tile_id:
                    raise QgsProcessingException(
                        "Encountered a STAC item without an id."
                    )
                tile_path = os.path.join(cache_dir, tile_id)
                index = done + 1

                if (
                    os.path.exists(tile_path)
                    and os.path.getsize(tile_path) > 0
                    and not force
                ):
                    feedback.pushInfo(
                        "[SKIP] {} {} of {} (cached)".format(
                            tile_id, index, total
                        )
                    )
                else:
                    assets = item.get("assets", {}) or {}
                    asset = assets.get("asset", {}) or {}
                    href = asset.get("href")
                    if not href:
                        raise QgsProcessingException(
                            "STAC item {} has no asset href.".format(tile_id)
                        )
                    size = _download_tile(
                        href, tile_path, context, feedback
                    )
                    if size is None:
                        raise QgsProcessingException(
                            "Failed to download DEM tile {} ({} of {})".format(
                                tile_id, index, total
                            )
                        )
                    feedback.pushInfo(
                        "[GET] {} {} of {} ({:.1f} MB)".format(
                            tile_id, index, total, size / 1e6
                        )
                    )

                tile_paths.append(tile_path)
                done += 1
                feedback.setProgress(int(80 * done / max(total, 1)))

            for tile_id, patch in patch_work:
                if feedback.isCanceled():
                    raise QgsProcessingException("Cancelled.")

                tile_path = os.path.join(cache_dir, tile_id)
                index = done + 1
                cached = (
                    os.path.exists(tile_path)
                    and os.path.getsize(tile_path) > 0
                    and not force
                )

                if cached:
                    size = None
                else:
                    size = _download_tile(
                        patch["url"], tile_path, context, feedback
                    )
                    if size is None:
                        raise QgsProcessingException(
                            "Failed to download patch tile {} "
                            "({} of {})".format(tile_id, index, total)
                        )

                # Safe to repeat: rewriting an already-correct CRS tag is a
                # metadata-only operation.
                _fix_tile_crs(
                    tile_path, patch["fix_crs"], context, feedback
                )

                if cached:
                    feedback.pushInfo(
                        "[PATCH][SKIP] {} {} of {} (cached)".format(
                            tile_id, index, total
                        )
                    )
                else:
                    feedback.pushInfo(
                        "[PATCH][GET] {} {} of {} ({:.1f} MB)".format(
                            tile_id, index, total, size / 1e6
                        )
                    )

                tile_paths.append(tile_path)
                done += 1
                feedback.setProgress(int(80 * done / max(total, 1)))

            if not tile_paths:
                raise QgsProcessingException(
                    "No DEM tiles were available after filtering."
                )

            feedback.setProgress(85)
            feedback.pushInfo(
                "Building VRT from {} tile(s)...".format(len(tile_paths))
            )
            vrt_path = os.path.join(vrt_dir, "dem_tiles.vrt")
            processing.run(
                "gdal:buildvirtualraster",
                {
                    "INPUT": tile_paths,
                    # Enum: 0=Average, 1=Highest, 2=Lowest.  Every tile is
                    # 2 ft, but Highest states the intent explicitly.
                    "RESOLUTION": 1,
                    "SEPARATE": False,
                    "PROJ_DIFFERENCE": False,
                    "OUTPUT": vrt_path,
                },
                context=context,
                feedback=feedback,
            )
            if not os.path.exists(vrt_path):
                raise QgsProcessingException(
                    "gdal:buildvirtualraster did not create the VRT."
                )

            feedback.setProgress(90)
            feedback.pushInfo(
                "Clipping to the buffered AOI at 2 ft (EPSG:3089)..."
            )
            processing.run(
                "gdal:warpreproject",
                {
                    "INPUT": vrt_path,
                    "SOURCE_CRS": "EPSG:3089",
                    "TARGET_CRS": "EPSG:3089",
                    "RESAMPLING": 0,
                    "NODATA": -999999.0,
                    "TARGET_RESOLUTION": 2.0,
                    "TARGET_EXTENT": "{},{},{},{}".format(
                        xmin, xmax, ymin, ymax
                    ),
                    "TARGET_EXTENT_CRS": "EPSG:3089",
                    "MULTITHREADING": True,
                    "OUTPUT": output_path,
                },
                context=context,
                feedback=feedback,
            )

            if (
                not os.path.exists(output_path)
                or os.path.getsize(output_path) == 0
            ):
                raise QgsProcessingException(
                    "The output DEM GeoTIFF was not created."
                )

            feedback.pushInfo("Wrote {}".format(output_path))
            feedback.setProgress(100)
            return {self.OUTPUT_RAW: output_path}

        except QgsProcessingException:
            raise
        except Exception as exc:
            raise QgsProcessingException(
                "DEM fetch failed: {}".format(exc)
            ) from exc
        finally:
            _drop_layers_under(
                context,
                [directory for directory in (vrt_dir, temporary_cache) if directory],
            )
            if vrt_dir:
                shutil.rmtree(vrt_dir, ignore_errors=True)
            if temporary_cache:
                shutil.rmtree(temporary_cache, ignore_errors=True)
