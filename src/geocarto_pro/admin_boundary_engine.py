"""VPN-free Chinese administrative boundary engine (T17).

One ``fetch_admin_boundary`` call resolves a study-area boundary through a strict, O(1) priority
chain and never scans a directory:

1. ``local_path`` - an explicit user-supplied ``.geojson`` / ``.json`` / ``.shp`` / ``.gpkg`` file
   is used as-is (converted and reprojected on demand);
2. deterministic cache - ``<cache_dir>/<adcode>[_full].json`` is read with a single ``is_file()``
   check; the default cache lives at ``~/.geocarto_pro/cache/admin_boundaries``;
3. Aliyun DataV GeoAtlas - ``https://geo.datav.aliyun.com/areas_v3/bound/<adcode>[_full].json``,
   reachable from mainland China without a VPN.  A successful download is written atomically to the
   cache together with a ``.meta.json`` sidecar and its child names are merged into a local name
   index so later city/county lookups by Chinese name stay offline.

Only the standard library is imported at module level.  ``requests`` is imported on the first
network call and ``osgeo.ogr`` / ``osgeo.osr`` only when a Shapefile/GeoPackage or a projected
output is requested, so importing the module and exporting WGS84 GeoJSON work without GDAL.
Every external collaborator (HTTP fetcher, clock, sleep) can be injected for fully offline tests.
"""
import hashlib
import json
import math
import numbers
import os
import re
import time
import urllib.request
import uuid
from datetime import datetime, timezone
from pathlib import Path

__all__ = [
    'ASIA_LCC_PROJ', 'CHINA_ALBERS_PROJ', 'DATA_VALID_BOUND_URL', 'DEFAULT_CACHE_DIR',
    'FETCH_ADMIN_BOUNDARY_TOOL_SCHEMA', 'OUTPUT_FORMATS', 'SUPPORTED_LOCAL_SUFFIXES',
    'AdminBoundaryError', 'RegionResolutionError', 'ADCODE_NAMES', 'infer_level',
    'normalize_output_format', 'normalize_region_name', 'normalize_target_crs', 'resolve_region',
    'build_boundary_url', 'fetch_admin_boundary', 'geojson_bbox',
]

DATA_VALID_BOUND_URL = 'https://geo.datav.aliyun.com/areas_v3/bound/{adcode}{suffix}.json'
DEFAULT_CACHE_DIR = Path.home() / '.geocarto_pro' / 'cache' / 'admin_boundaries'

# China Albers equal-area conic (the de-facto academic projection for national/regional maps).
CHINA_ALBERS_PROJ = ('+proj=aea +lat_1=25 +lat_2=47 +lat_0=0 +lon_0=105 +x_0=0 +y_0=0 '
                     '+datum=WGS84 +units=m +no_defs')
# ESRI WKID 102012 (Asia Lambert Conformal Conic) as PROJ4, so no pyproj dependency is needed.
ASIA_LCC_PROJ = ('+proj=lcc +lat_1=15 +lat_2=65 +lat_0=30 +lon_0=95 +x_0=0 +y_0=0 '
                 '+datum=WGS84 +units=m +no_defs')

WGS84 = 'EPSG:4326'
CGCS2000 = 'EPSG:4490'
ALBERS_LABEL = 'ALBERS_CHINA'
LCC_LABEL = 'ESRI:102012'

OUTPUT_FORMATS = ('geojson', 'shapefile', 'gpkg')
FORMAT_ALIASES = {
    'geojson': 'geojson', 'json': 'geojson',
    'shp': 'shapefile', 'shape': 'shapefile', 'shapefile': 'shapefile',
    'esri shapefile': 'shapefile', 'gpkg': 'gpkg', 'geopackage': 'gpkg',
}
OUTPUT_SUFFIXES = {'geojson': '.geojson', 'shapefile': '.shp', 'gpkg': '.gpkg'}
FORMAT_SUFFIXES = {'geojson': ('.geojson', '.json'), 'shapefile': ('.shp',), 'gpkg': ('.gpkg',)}

SUPPORTED_LOCAL_SUFFIXES = ('.geojson', '.json', '.shp', '.gpkg')
CACHE_VERSION = 1
NAME_INDEX_FILENAME = '_name_index.json'
HTTP_TIMEOUT = 15.0
HTTP_MAX_RETRIES = 2
HTTP_BACKOFF_SECONDS = 0.4
USER_AGENT = 'GeoCarto-Pro/0.4 admin-boundary-engine'

# ----------------------------------------------------------------------------------------------
# Offline region registry: 34 province-level units plus provincial capitals / major cities
# ----------------------------------------------------------------------------------------------
# (adcode, official name, extra aliases).  Short forms are also derived by stripping the generic
# 省/市/自治区 suffix, so "甘肃" / "甘肃省" / "620000" all resolve to the same entry.
STATIC_REGIONS = (
    (110000, '北京市', ('北京', '京')),
    (120000, '天津市', ('天津', '津')),
    (130000, '河北省', ('河北', '冀')),
    (140000, '山西省', ('山西', '晋')),
    (150000, '内蒙古自治区', ('内蒙古',)),
    (210000, '辽宁省', ('辽宁', '辽')),
    (220000, '吉林省', ('吉林', '吉')),
    (230000, '黑龙江省', ('黑龙江', '黑')),
    (310000, '上海市', ('上海', '沪')),
    (320000, '江苏省', ('江苏', '苏')),
    (330000, '浙江省', ('浙江', '浙')),
    (340000, '安徽省', ('安徽', '皖')),
    (350000, '福建省', ('福建', '闽')),
    (360000, '江西省', ('江西', '赣')),
    (370000, '山东省', ('山东', '鲁')),
    (410000, '河南省', ('河南', '豫')),
    (420000, '湖北省', ('湖北', '鄂')),
    (430000, '湖南省', ('湖南', '湘')),
    (440000, '广东省', ('广东', '粤')),
    (450000, '广西壮族自治区', ('广西',)),
    (460000, '海南省', ('海南', '琼')),
    (500000, '重庆市', ('重庆', '渝')),
    (510000, '四川省', ('四川', '川', '蜀')),
    (520000, '贵州省', ('贵州', '黔')),
    (530000, '云南省', ('云南', '滇')),
    (540000, '西藏自治区', ('西藏',)),
    (610000, '陕西省', ('陕西', '陕', '秦')),
    (620000, '甘肃省', ('甘肃', '甘', '陇')),
    (630000, '青海省', ('青海', '青')),
    (640000, '宁夏回族自治区', ('宁夏',)),
    (650000, '新疆维吾尔自治区', ('新疆',)),
    (710000, '台湾省', ('台湾', '台')),
    (810000, '香港特别行政区', ('香港', '港')),
    (820000, '澳门特别行政区', ('澳门', '澳')),
    # All 333 prefecture-level divisions (293 prefecture-level cities, 30 autonomous
    # prefectures, 7 prefectures, 3 leagues), with their common short names.  The table
    # stays fully offline: no network, GDAL or extra dependency is needed to turn
    # "茂名" / "大理" / "喀什地区" into a 6-digit adcode.
    (130100, '石家庄市', ('石家庄',)),
    (130200, '唐山市', ('唐山',)),
    (130300, '秦皇岛市', ('秦皇岛',)),
    (130400, '邯郸市', ('邯郸',)),
    (130500, '邢台市', ('邢台',)),
    (130600, '保定市', ('保定',)),
    (130700, '张家口市', ('张家口',)),
    (130800, '承德市', ('承德',)),
    (130900, '沧州市', ('沧州',)),
    (131000, '廊坊市', ('廊坊',)),
    (131100, '衡水市', ('衡水',)),
    (140100, '太原市', ('太原',)),
    (140200, '大同市', ('大同',)),
    (140300, '阳泉市', ('阳泉',)),
    (140400, '长治市', ('长治',)),
    (140500, '晋城市', ('晋城',)),
    (140600, '朔州市', ('朔州',)),
    (140700, '晋中市', ('晋中',)),
    (140800, '运城市', ('运城',)),
    (140900, '忻州市', ('忻州',)),
    (141000, '临汾市', ('临汾',)),
    (141100, '吕梁市', ('吕梁',)),
    (150100, '呼和浩特市', ('呼和浩特',)),
    (150200, '包头市', ('包头',)),
    (150300, '乌海市', ('乌海',)),
    (150400, '赤峰市', ('赤峰',)),
    (150500, '通辽市', ('通辽',)),
    (150600, '鄂尔多斯市', ('鄂尔多斯',)),
    (150700, '呼伦贝尔市', ('呼伦贝尔',)),
    (150800, '巴彦淖尔市', ('巴彦淖尔',)),
    (150900, '乌兰察布市', ('乌兰察布',)),
    (152200, '兴安盟', ('兴安',)),
    (152500, '锡林郭勒盟', ('锡林郭勒',)),
    (152900, '阿拉善盟', ('阿拉善',)),
    (210100, '沈阳市', ('沈阳',)),
    (210200, '大连市', ('大连',)),
    (210300, '鞍山市', ('鞍山',)),
    (210400, '抚顺市', ('抚顺',)),
    (210500, '本溪市', ('本溪',)),
    (210600, '丹东市', ('丹东',)),
    (210700, '锦州市', ('锦州',)),
    (210800, '营口市', ('营口',)),
    (210900, '阜新市', ('阜新',)),
    (211000, '辽阳市', ('辽阳',)),
    (211100, '盘锦市', ('盘锦',)),
    (211200, '铁岭市', ('铁岭',)),
    (211300, '朝阳市', ('朝阳',)),
    (211400, '葫芦岛市', ('葫芦岛',)),
    (220100, '长春市', ('长春',)),
    (220200, '吉林市', ('吉林',)),
    (220300, '四平市', ('四平',)),
    (220400, '辽源市', ('辽源',)),
    (220500, '通化市', ('通化',)),
    (220600, '白山市', ('白山',)),
    (220700, '松原市', ('松原',)),
    (220800, '白城市', ('白城',)),
    (222400, '延边朝鲜族自治州', ('延边',)),
    (230100, '哈尔滨市', ('哈尔滨',)),
    (230200, '齐齐哈尔市', ('齐齐哈尔',)),
    (230300, '鸡西市', ('鸡西',)),
    (230400, '鹤岗市', ('鹤岗',)),
    (230500, '双鸭山市', ('双鸭山',)),
    (230600, '大庆市', ('大庆',)),
    (230700, '伊春市', ('伊春',)),
    (230800, '佳木斯市', ('佳木斯',)),
    (230900, '七台河市', ('七台河',)),
    (231000, '牡丹江市', ('牡丹江',)),
    (231100, '黑河市', ('黑河',)),
    (231200, '绥化市', ('绥化',)),
    (232700, '大兴安岭地区', ('大兴安岭',)),
    (320100, '南京市', ('南京',)),
    (320200, '无锡市', ('无锡',)),
    (320300, '徐州市', ('徐州',)),
    (320400, '常州市', ('常州',)),
    (320500, '苏州市', ('苏州',)),
    (320600, '南通市', ('南通',)),
    (320700, '连云港市', ('连云港',)),
    (320800, '淮安市', ('淮安',)),
    (320900, '盐城市', ('盐城',)),
    (321000, '扬州市', ('扬州',)),
    (321100, '镇江市', ('镇江',)),
    (321200, '泰州市', ('泰州',)),
    (321300, '宿迁市', ('宿迁',)),
    (330100, '杭州市', ('杭州',)),
    (330200, '宁波市', ('宁波',)),
    (330300, '温州市', ('温州',)),
    (330400, '嘉兴市', ('嘉兴',)),
    (330500, '湖州市', ('湖州',)),
    (330600, '绍兴市', ('绍兴',)),
    (330700, '金华市', ('金华',)),
    (330800, '衢州市', ('衢州',)),
    (330900, '舟山市', ('舟山',)),
    (331000, '台州市', ('台州',)),
    (331100, '丽水市', ('丽水',)),
    (340100, '合肥市', ('合肥',)),
    (340200, '芜湖市', ('芜湖',)),
    (340300, '蚌埠市', ('蚌埠',)),
    (340400, '淮南市', ('淮南',)),
    (340500, '马鞍山市', ('马鞍山',)),
    (340600, '淮北市', ('淮北',)),
    (340700, '铜陵市', ('铜陵',)),
    (340800, '安庆市', ('安庆',)),
    (341000, '黄山市', ('黄山',)),
    (341100, '滁州市', ('滁州',)),
    (341200, '阜阳市', ('阜阳',)),
    (341300, '宿州市', ('宿州',)),
    (341500, '六安市', ('六安',)),
    (341600, '亳州市', ('亳州',)),
    (341700, '池州市', ('池州',)),
    (341800, '宣城市', ('宣城',)),
    (350100, '福州市', ('福州',)),
    (350200, '厦门市', ('厦门',)),
    (350300, '莆田市', ('莆田',)),
    (350400, '三明市', ('三明',)),
    (350500, '泉州市', ('泉州',)),
    (350600, '漳州市', ('漳州',)),
    (350700, '南平市', ('南平',)),
    (350800, '龙岩市', ('龙岩',)),
    (350900, '宁德市', ('宁德',)),
    (360100, '南昌市', ('南昌',)),
    (360200, '景德镇市', ('景德镇',)),
    (360300, '萍乡市', ('萍乡',)),
    (360400, '九江市', ('九江',)),
    (360500, '新余市', ('新余',)),
    (360600, '鹰潭市', ('鹰潭',)),
    (360700, '赣州市', ('赣州',)),
    (360800, '吉安市', ('吉安',)),
    (360900, '宜春市', ('宜春',)),
    (361000, '抚州市', ('抚州',)),
    (361100, '上饶市', ('上饶',)),
    (370100, '济南市', ('济南',)),
    (370200, '青岛市', ('青岛',)),
    (370300, '淄博市', ('淄博',)),
    (370400, '枣庄市', ('枣庄',)),
    (370500, '东营市', ('东营',)),
    (370600, '烟台市', ('烟台',)),
    (370700, '潍坊市', ('潍坊',)),
    (370800, '济宁市', ('济宁',)),
    (370900, '泰安市', ('泰安',)),
    (371000, '威海市', ('威海',)),
    (371100, '日照市', ('日照',)),
    (371300, '临沂市', ('临沂',)),
    (371400, '德州市', ('德州',)),
    (371500, '聊城市', ('聊城',)),
    (371600, '滨州市', ('滨州',)),
    (371700, '菏泽市', ('菏泽',)),
    (410100, '郑州市', ('郑州',)),
    (410200, '开封市', ('开封',)),
    (410300, '洛阳市', ('洛阳',)),
    (410400, '平顶山市', ('平顶山',)),
    (410500, '安阳市', ('安阳',)),
    (410600, '鹤壁市', ('鹤壁',)),
    (410700, '新乡市', ('新乡',)),
    (410800, '焦作市', ('焦作',)),
    (410900, '濮阳市', ('濮阳',)),
    (411000, '许昌市', ('许昌',)),
    (411100, '漯河市', ('漯河',)),
    (411200, '三门峡市', ('三门峡',)),
    (411300, '南阳市', ('南阳',)),
    (411400, '商丘市', ('商丘',)),
    (411500, '信阳市', ('信阳',)),
    (411600, '周口市', ('周口',)),
    (411700, '驻马店市', ('驻马店',)),
    (420100, '武汉市', ('武汉',)),
    (420200, '黄石市', ('黄石',)),
    (420300, '十堰市', ('十堰',)),
    (420500, '宜昌市', ('宜昌',)),
    (420600, '襄阳市', ('襄阳',)),
    (420700, '鄂州市', ('鄂州',)),
    (420800, '荆门市', ('荆门',)),
    (420900, '孝感市', ('孝感',)),
    (421000, '荆州市', ('荆州',)),
    (421100, '黄冈市', ('黄冈',)),
    (421200, '咸宁市', ('咸宁',)),
    (421300, '随州市', ('随州',)),
    (422800, '恩施土家族苗族自治州', ('恩施',)),
    (430100, '长沙市', ('长沙',)),
    (430200, '株洲市', ('株洲',)),
    (430300, '湘潭市', ('湘潭',)),
    (430400, '衡阳市', ('衡阳',)),
    (430500, '邵阳市', ('邵阳',)),
    (430600, '岳阳市', ('岳阳',)),
    (430700, '常德市', ('常德',)),
    (430800, '张家界市', ('张家界',)),
    (430900, '益阳市', ('益阳',)),
    (431000, '郴州市', ('郴州',)),
    (431100, '永州市', ('永州',)),
    (431200, '怀化市', ('怀化',)),
    (431300, '娄底市', ('娄底',)),
    (433100, '湘西土家族苗族自治州', ('湘西',)),
    (440100, '广州市', ('广州',)),
    (440200, '韶关市', ('韶关',)),
    (440300, '深圳市', ('深圳',)),
    (440400, '珠海市', ('珠海',)),
    (440500, '汕头市', ('汕头',)),
    (440600, '佛山市', ('佛山',)),
    (440700, '江门市', ('江门',)),
    (440800, '湛江市', ('湛江',)),
    (440900, '茂名市', ('茂名',)),
    (441200, '肇庆市', ('肇庆',)),
    (441300, '惠州市', ('惠州',)),
    (441400, '梅州市', ('梅州',)),
    (441500, '汕尾市', ('汕尾',)),
    (441600, '河源市', ('河源',)),
    (441700, '阳江市', ('阳江',)),
    (441800, '清远市', ('清远',)),
    (441900, '东莞市', ('东莞',)),
    (442000, '中山市', ('中山',)),
    (445100, '潮州市', ('潮州',)),
    (445200, '揭阳市', ('揭阳',)),
    (445300, '云浮市', ('云浮',)),
    (450100, '南宁市', ('南宁',)),
    (450200, '柳州市', ('柳州',)),
    (450300, '桂林市', ('桂林',)),
    (450400, '梧州市', ('梧州',)),
    (450500, '北海市', ('北海',)),
    (450600, '防城港市', ('防城港',)),
    (450700, '钦州市', ('钦州',)),
    (450800, '贵港市', ('贵港',)),
    (450900, '玉林市', ('玉林',)),
    (451000, '百色市', ('百色',)),
    (451100, '贺州市', ('贺州',)),
    (451200, '河池市', ('河池',)),
    (451300, '来宾市', ('来宾',)),
    (451400, '崇左市', ('崇左',)),
    (460100, '海口市', ('海口',)),
    (460200, '三亚市', ('三亚',)),
    (460300, '三沙市', ('三沙',)),
    (460400, '儋州市', ('儋州',)),
    (510100, '成都市', ('成都',)),
    (510300, '自贡市', ('自贡',)),
    (510400, '攀枝花市', ('攀枝花',)),
    (510500, '泸州市', ('泸州',)),
    (510600, '德阳市', ('德阳',)),
    (510700, '绵阳市', ('绵阳',)),
    (510800, '广元市', ('广元',)),
    (510900, '遂宁市', ('遂宁',)),
    (511000, '内江市', ('内江',)),
    (511100, '乐山市', ('乐山',)),
    (511300, '南充市', ('南充',)),
    (511400, '眉山市', ('眉山',)),
    (511500, '宜宾市', ('宜宾',)),
    (511600, '广安市', ('广安',)),
    (511700, '达州市', ('达州',)),
    (511800, '雅安市', ('雅安',)),
    (511900, '巴中市', ('巴中',)),
    (512000, '资阳市', ('资阳',)),
    (513200, '阿坝藏族羌族自治州', ('阿坝',)),
    (513300, '甘孜藏族自治州', ('甘孜',)),
    (513400, '凉山彝族自治州', ('凉山',)),
    (520100, '贵阳市', ('贵阳',)),
    (520200, '六盘水市', ('六盘水',)),
    (520300, '遵义市', ('遵义',)),
    (520400, '安顺市', ('安顺',)),
    (520500, '毕节市', ('毕节',)),
    (520600, '铜仁市', ('铜仁',)),
    (522300, '黔西南布依族苗族自治州', ('黔西南',)),
    (522600, '黔东南苗族侗族自治州', ('黔东南',)),
    (522700, '黔南布依族苗族自治州', ('黔南',)),
    (530100, '昆明市', ('昆明',)),
    (530300, '曲靖市', ('曲靖',)),
    (530400, '玉溪市', ('玉溪',)),
    (530500, '保山市', ('保山',)),
    (530600, '昭通市', ('昭通',)),
    (530700, '丽江市', ('丽江',)),
    (530800, '普洱市', ('普洱',)),
    (530900, '临沧市', ('临沧',)),
    (532300, '楚雄彝族自治州', ('楚雄',)),
    (532500, '红河哈尼族彝族自治州', ('红河',)),
    (532600, '文山壮族苗族自治州', ('文山',)),
    (532800, '西双版纳傣族自治州', ('西双版纳',)),
    (532900, '大理白族自治州', ('大理',)),
    (533100, '德宏傣族景颇族自治州', ('德宏',)),
    (533300, '怒江傈僳族自治州', ('怒江',)),
    (533400, '迪庆藏族自治州', ('迪庆',)),
    (540100, '拉萨市', ('拉萨',)),
    (540200, '日喀则市', ('日喀则',)),
    (540300, '昌都市', ('昌都',)),
    (540400, '林芝市', ('林芝',)),
    (540500, '山南市', ('山南',)),
    (540600, '那曲市', ('那曲',)),
    (542500, '阿里地区', ('阿里',)),
    (610100, '西安市', ('西安',)),
    (610200, '铜川市', ('铜川',)),
    (610300, '宝鸡市', ('宝鸡',)),
    (610400, '咸阳市', ('咸阳',)),
    (610500, '渭南市', ('渭南',)),
    (610600, '延安市', ('延安',)),
    (610700, '汉中市', ('汉中',)),
    (610800, '榆林市', ('榆林',)),
    (610900, '安康市', ('安康',)),
    (611000, '商洛市', ('商洛',)),
    (620100, '兰州市', ('兰州',)),
    (620200, '嘉峪关市', ('嘉峪关',)),
    (620300, '金昌市', ('金昌',)),
    (620400, '白银市', ('白银',)),
    (620500, '天水市', ('天水',)),
    (620600, '武威市', ('武威',)),
    (620700, '张掖市', ('张掖',)),
    (620800, '平凉市', ('平凉',)),
    (620900, '酒泉市', ('酒泉',)),
    (621000, '庆阳市', ('庆阳',)),
    (621100, '定西市', ('定西',)),
    (621200, '陇南市', ('陇南',)),
    (622900, '临夏回族自治州', ('临夏',)),
    (623000, '甘南藏族自治州', ('甘南',)),
    (630100, '西宁市', ('西宁',)),
    (630200, '海东市', ('海东',)),
    (632200, '海北藏族自治州', ('海北',)),
    (632300, '黄南藏族自治州', ('黄南',)),
    (632500, '海南藏族自治州', ('海南州',)),
    (632600, '果洛藏族自治州', ('果洛',)),
    (632700, '玉树藏族自治州', ('玉树',)),
    (632800, '海西蒙古族藏族自治州', ('海西',)),
    (640100, '银川市', ('银川',)),
    (640200, '石嘴山市', ('石嘴山',)),
    (640300, '吴忠市', ('吴忠',)),
    (640400, '固原市', ('固原',)),
    (640500, '中卫市', ('中卫',)),
    (650100, '乌鲁木齐市', ('乌鲁木齐',)),
    (650200, '克拉玛依市', ('克拉玛依',)),
    (650400, '吐鲁番市', ('吐鲁番',)),
    (650500, '哈密市', ('哈密',)),
    (652300, '昌吉回族自治州', ('昌吉',)),
    (652700, '博尔塔拉蒙古自治州', ('博尔塔拉',)),
    (652800, '巴音郭楞蒙古自治州', ('巴音郭楞',)),
    (652900, '阿克苏地区', ('阿克苏',)),
    (653000, '克孜勒苏柯尔克孜自治州', ('克孜勒苏',)),
    (653100, '喀什地区', ('喀什',)),
    (653200, '和田地区', ('和田',)),
    (654000, '伊犁哈萨克自治州', ('伊犁',)),
    (654200, '塔城地区', ('塔城',)),
    (654300, '阿勒泰地区', ('阿勒泰',)),
)

# Well-known administrative suffix, stripped repeatedly ("杭州市西湖区" -> "杭州市西湖").
_SUFFIX_RE = re.compile(r'(特别行政区|维吾尔自治区|壮族自治区|回族自治区|自治区|自治州|地区|盟|省|市|县|区)$')
_ADCODE_RE = re.compile(r'^\d{6}$')
_STEM_ADCODE_RE = re.compile(r'(\d{6})')


class AdminBoundaryError(Exception):
    """Base error of the administrative boundary engine (resolution, IO, HTTP, GDAL)."""


class RegionResolutionError(AdminBoundaryError):
    """A region name is unknown or matches several adcodes; carries the candidate list."""

    def __init__(self, message, candidates=None):
        super().__init__(message)
        self.candidates = list(candidates or [])


def normalize_region_name(value):
    """Return the comparable short form of a Chinese administrative name.

    Surrounding whitespace is removed and generic suffixes (省/市/区/自治区/自治州/地区/盟/县 and
    the two special administrative regions) are stripped iteratively, so "甘肃省" -> "甘肃" and
    "广西壮族自治区" -> "广西" (an explicit alias is not even needed for the short form).
    """
    text = re.sub(r'\s+', '', str(value or ''))
    if not text:
        return ''
    previous = None
    while previous != text:
        previous = text
        text = _SUFFIX_RE.sub('', text)
    return text


def _build_static_index():
    by_adcode = {}
    by_name = {}
    for adcode, name, aliases in STATIC_REGIONS:
        key = '%06d' % adcode
        by_adcode[key] = name
        by_name[name] = key
        for alias in aliases:
            by_name.setdefault(alias, key)
    return by_adcode, by_name


_ADCODE_TO_NAME, _NAME_TO_ADCODE = _build_static_index()
# Public read-only views used by tests and by the MCP layer.
ADCODE_NAMES = dict(_ADCODE_TO_NAME)


def infer_level(adcode):
    """Infer 'province' / 'city' / 'district' from the trailing zeros of a 6-digit adcode."""
    if adcode is None:
        return None
    code = int(adcode)
    if code % 10000 == 0:
        return 'province'
    if code % 100 == 0:
        return 'city'
    return 'district'


def _as_adcode(value):
    """Parse an int / integral string into a 6-digit adcode string, else None."""
    if isinstance(value, bool):
        return None
    if isinstance(value, numbers.Integral):
        code = int(value)
    elif isinstance(value, float) and value.is_integer():
        code = int(value)
    elif isinstance(value, str):
        text = value.strip()
        if not _ADCODE_RE.match(text):
            return None
        code = int(text)
    else:
        return None
    if code <= 0 or code > 999999:
        return None
    return '%06d' % code


def normalize_output_format(output_format):
    """Normalize 'shp' / 'shapefile' / 'geojson' / 'gpkg' aliases to a canonical format name."""
    if not isinstance(output_format, str) or not output_format.strip():
        raise AdminBoundaryError('output_format must be one of %s' % ', '.join(OUTPUT_FORMATS))
    key = ' '.join(output_format.strip().lower().split())
    if key not in FORMAT_ALIASES:
        raise AdminBoundaryError('unknown output_format %r (choose from %s)'
                                 % (output_format, ', '.join(OUTPUT_FORMATS)))
    return FORMAT_ALIASES[key]


def normalize_target_crs(target_crs):
    """Normalize a CRS request to a token accepted by this engine.

    Returns ``'EPSG:4326'``, ``'EPSG:4490'`` (CGCS2000), ``'ALBERS_CHINA'``, ``'ESRI:102012'``
    (Asia LCC), another ``EPSG:<code>``/``ESRI:<code>`` pair, or a raw PROJ4/WKT string.
    """
    if target_crs is None or isinstance(target_crs, bool):
        raise AdminBoundaryError('target_crs must be a CRS name, WKID, PROJ4 or WKT string')
    if isinstance(target_crs, numbers.Integral):
        code = int(target_crs)
        if code <= 0:
            raise AdminBoundaryError('target_crs must be a positive well-known id')
        return LCC_LABEL if code == 102012 else 'EPSG:%d' % code
    text = str(target_crs).strip()
    if not text:
        raise AdminBoundaryError('target_crs must not be empty')
    key = ' '.join(text.lower().split())
    aliases = {
        'wgs84': WGS84, 'wgs 84': WGS84, 'wgs-84': WGS84, '4326': WGS84, 'epsg:4326': WGS84,
        'cgcs2000': CGCS2000, 'cgcs 2000': CGCS2000, 'cgcs-2000': CGCS2000, '4490': CGCS2000,
        'epsg:4490': CGCS2000, 'china_geodetic_2000': CGCS2000,
        'albers': ALBERS_LABEL, 'albers_china': ALBERS_LABEL, 'china_albers': ALBERS_LABEL,
        'china albers': ALBERS_LABEL, 'aea': ALBERS_LABEL,
        'lcc': LCC_LABEL, 'asia_lcc': LCC_LABEL, 'asia lcc': LCC_LABEL, '102012': LCC_LABEL,
        'epsg:102012': LCC_LABEL, 'esri:102012': LCC_LABEL, 'asia_lcc_102012': LCC_LABEL,
    }
    if key in aliases:
        return aliases[key]
    match = re.fullmatch(r'(?i)(epsg|esri)[:\s]*(\d{1,6})', text)
    if match:
        return '%s:%d' % (match.group(1).upper(), int(match.group(2)))
    if text.isdigit():
        code = int(text)
        return LCC_LABEL if code == 102012 else 'EPSG:%d' % code
    if text.startswith('+proj='):
        return ' '.join(text.split())
    if text.startswith('PROJCS[') or text.startswith('GEOGCS[') or text.startswith('COMPD_CS['):
        return text
    raise AdminBoundaryError('unsupported target_crs %r (use EPSG:4326, CGCS2000, Albers, LCC, '
                             'an EPSG code, or a PROJ4/WKT string)' % (target_crs,))


# ----------------------------------------------------------------------------------------------
# Deterministic cache + name index (single stat, no directory scanning)
# ----------------------------------------------------------------------------------------------
def _cache_root(cache_dir):
    return Path(cache_dir).expanduser() if cache_dir is not None else Path(DEFAULT_CACHE_DIR)


def _cache_filename(adcode, include_sub_districts):
    return '%s%s.json' % (adcode, '_full' if include_sub_districts else '')


def _cache_file(cache_root, adcode, include_sub_districts):
    return Path(cache_root) / _cache_filename(adcode, include_sub_districts)


def _meta_file(cache_file):
    return Path(cache_file).with_suffix('.meta.json')


def _unlink(path):
    try:
        Path(path).unlink()
    except OSError:
        pass


def _atomic_write_text(path, text):
    """Write UTF-8 text through a same-directory temporary file and ``os.replace``."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.parent / ('.%s.%d.%s.tmp' % (target.name, os.getpid(), uuid.uuid4().hex[:8]))
    try:
        with open(str(temporary), 'w', encoding='utf-8', newline='\n') as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(str(temporary), str(target))
    except Exception:
        _unlink(temporary)
        raise


def _dumps(payload):
    return json.dumps(payload, ensure_ascii=False, separators=(',', ':'))


def _load_name_index(cache_root):
    """Read the flat ``{name: adcode}`` sidecar index; malformed files are ignored."""
    path = Path(cache_root) / NAME_INDEX_FILENAME
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    index = {}
    for name, value in data.items():
        adcode = _as_adcode(value)
        if adcode is not None and isinstance(name, str) and name.strip():
            index[name.strip()] = int(adcode)
    return index


def _harvest_name_index(cache_root, payload):
    """Merge child names from a fetched ``_full`` payload into the offline name index."""
    harvested = {}
    for feature in payload.get('features') or []:
        properties = (feature or {}).get('properties') or {}
        adcode = _as_adcode(properties.get('adcode'))
        name = properties.get('name')
        if adcode is None or not isinstance(name, str) or not name.strip():
            continue
        name = name.strip()
        if _NAME_TO_ADCODE.get(name) == adcode:
            continue  # already in the static table
        harvested[name] = int(adcode)
    if not harvested:
        return
    existing = _load_name_index(cache_root)
    merged = dict(existing)
    merged.update(harvested)
    if merged == existing:
        return
    text = json.dumps(merged, ensure_ascii=False, indent=0, sort_keys=True)
    try:
        _atomic_write_text(Path(cache_root) / NAME_INDEX_FILENAME, text)
    except OSError:
        pass  # the name index is an optimization; a read-only cache must not fail the fetch


def _write_meta(cache_file, adcode, name, level, include_sub_districts, source_url, text, payload, bbox):
    meta = {
        'engine': 'geocarto-pro/admin_boundary_engine',
        'version': CACHE_VERSION,
        'adcode': int(adcode),
        'name': name,
        'level': level,
        'include_sub_districts': bool(include_sub_districts),
        'source_url': source_url,
        'fetched_at': datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
        'feature_count': len(payload.get('features') or []),
        'bbox_wgs84': bbox,
        'crs': WGS84,
        'size_bytes': len(text.encode('utf-8')),
        'sha256': hashlib.sha256(text.encode('utf-8')).hexdigest(),
    }
    _atomic_write_text(_meta_file(cache_file),
                       json.dumps(meta, ensure_ascii=False, indent=2, sort_keys=True))


# ----------------------------------------------------------------------------------------------
# Query resolution
# ----------------------------------------------------------------------------------------------
def _region_result(adcode, name, matched_by):
    return {'adcode': int(adcode), 'name': name, 'level': infer_level(adcode),
            'matched_by': matched_by}


def _label(adcode, fallback=None):
    return '%s (%s)' % (_ADCODE_TO_NAME.get(adcode) or fallback or 'unknown', adcode)


def _name_entries(cache_root):
    """``(raw, normalized, adcode, canonical)`` tuples from the static table plus cache index."""
    entries = []
    for adcode, name, aliases in STATIC_REGIONS:
        code = '%06d' % adcode
        for alias in (name,) + tuple(aliases):
            entries.append((alias, normalize_region_name(alias), code, name))
    for name, adcode in _load_name_index(cache_root).items():
        if isinstance(name, str) and name.strip():
            entries.append((name, normalize_region_name(name), '%06d' % adcode, name))
    return entries


def _select_exact(matches, text):
    adcodes = sorted({adcode for adcode, _ in matches})
    if len(adcodes) != 1:
        raise RegionResolutionError(
            'region %r matches several adcodes: %s'
            % (text, ', '.join(_label(code) for code in adcodes)), adcodes)
    canonical = next(name for adcode, name in matches if adcode == adcodes[0])
    return _region_result(adcodes[0], canonical, 'name')


def _select_best(matches, text):
    best = max(score for score, _, _ in matches)
    adcodes = sorted({adcode for score, adcode, _ in matches if score == best})
    if len(adcodes) != 1:
        raise RegionResolutionError(
            'region %r is ambiguous: %s'
            % (text, ', '.join(_label(code) for code in adcodes)), adcodes)
    canonical = next(name for score, adcode, name in matches
                     if adcode == adcodes[0] and score == best)
    return _region_result(adcodes[0], canonical, 'name')


def _resolve_name(text, cache_root):
    """Resolve a Chinese name against the static table and the harvested cache index."""
    compact = re.sub(r'\s+', '', str(text))
    normalized = normalize_region_name(compact)
    if not normalized:
        raise AdminBoundaryError('region name must contain Chinese characters or an adcode')
    entries = _name_entries(cache_root)

    # An exact canonical-name hit ("吉林市") must win over a suffix-stripped collision ("吉林" is
    # both the province and the city short form), so explicit full names stay unambiguous.
    raw_exact = [(adcode, canonical) for raw, norm, adcode, canonical in entries
                 if canonical == compact]
    if raw_exact:
        return _select_exact(raw_exact, text)
    exact = [(adcode, canonical) for raw, norm, adcode, canonical in entries
             if norm == normalized]
    if exact:
        adcodes = sorted({adcode for adcode, _ in exact})
        # "吉林" / "海南" are both a province short form and a prefecture short form; the common
        # convention (and the historical behaviour) is the province-level unit.
        provinces = [code for code in adcodes if int(code) % 10000 == 0]
        if len(adcodes) > 1 and len(provinces) == 1:
            return _region_result(provinces[0], _ADCODE_TO_NAME.get(provinces[0]), 'name')
        return _select_exact(exact, text)

    # A compound request such as "杭州市西湖区" should resolve to its most specific trailing unit.
    suffix = [(len(raw), adcode, canonical) for raw, norm, adcode, canonical in entries
              if len(raw) >= 2 and compact.endswith(raw)]
    if suffix:
        return _select_best(suffix, text)

    partial = []
    for raw, norm, adcode, canonical in entries:
        if len(raw) >= 2 and raw in compact:
            partial.append(((len(raw), compact.rfind(raw)), adcode, canonical))
        elif len(norm) >= 2 and len(normalized) >= 2 and norm in normalized:
            partial.append(((len(norm), normalized.rfind(norm)), adcode, canonical))
        elif len(norm) >= 2 and len(normalized) >= 2 and normalized in norm:
            partial.append(((len(norm), 0), adcode, canonical))
    if partial:
        return _select_best(partial, text)

    raise AdminBoundaryError(
        'unknown region %r: the offline table covers 34 province-level units and all 333 '
        'prefecture-level divisions; pass a 6-digit adcode (e.g. "330106") or first fetch the '
        'parent with include_sub_districts=True so its district names land in %s'
        % (text, NAME_INDEX_FILENAME))


def resolve_region(query, cache_dir=None):
    """Resolve a region name / short form / 6-digit adcode into ``adcode``, ``name`` and ``level``.

    Returns ``{'adcode': int, 'name': str | None, 'level': str | None, 'matched_by': str}``.
    ``matched_by`` is ``'adcode'``, ``'name'`` or ``'cache_index'`` (harvested ``_full`` names).
    """
    if query is None or (isinstance(query, str) and not query.strip()):
        raise AdminBoundaryError('query must be a Chinese region name or a 6-digit adcode')
    if isinstance(query, bool):
        raise AdminBoundaryError('query must be a Chinese region name or a 6-digit adcode')
    if not isinstance(query, (str, numbers.Integral)):
        raise AdminBoundaryError('query must be a Chinese region name or a 6-digit adcode')

    cache_root = _cache_root(cache_dir)
    text = str(query).strip()
    adcode = _as_adcode(text)
    if adcode is not None:
        name = _ADCODE_TO_NAME.get(adcode)
        matched_by = 'adcode'
        if name is None:
            for indexed_name, indexed_adcode in _load_name_index(cache_root).items():
                if '%06d' % indexed_adcode == adcode:
                    name = indexed_name
                    matched_by = 'cache_index'
                    break
        return _region_result(adcode, name, matched_by)
    if text.isdigit():
        raise AdminBoundaryError('adcode must be exactly 6 digits, got %r' % text)
    return _resolve_name(text, cache_root)


# ----------------------------------------------------------------------------------------------
# HTTP fetch with retry and injectable fetcher
# ----------------------------------------------------------------------------------------------
def build_boundary_url(adcode, include_sub_districts=False):
    """Build the DataV GeoAtlas URL for one adcode (``_full`` adds the child districts)."""
    return DATA_VALID_BOUND_URL.format(adcode='%06d' % int(adcode),
                                       suffix='_full' if include_sub_districts else '')


def _default_fetcher(url, timeout=HTTP_TIMEOUT):
    """GET a JSON document; prefer ``requests`` (imported lazily) and fall back to urllib.

    Both paths bypass the system proxy: a WPAD/VPN proxy must never be consulted for a domestic
    open-data endpoint, which is exactly the failure mode this engine exists to avoid.
    """
    try:
        import requests
    except ImportError:
        requests = None
    if requests is not None:
        session = requests.Session()
        session.trust_env = False
        try:
            response = session.get(url, timeout=timeout, headers={'User-Agent': USER_AGENT})
            if response.status_code != 200:
                raise AdminBoundaryError('HTTP %s from %s' % (response.status_code, url))
            return response.json()
        finally:
            session.close()
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    request = urllib.request.Request(url, headers={'User-Agent': USER_AGENT})
    with opener.open(request, timeout=timeout) as response:
        return json.loads(response.read().decode('utf-8'))


def _coerce_payload(raw, url):
    if isinstance(raw, dict):
        payload = raw
    elif isinstance(raw, (bytes, bytearray)):
        try:
            payload = json.loads(bytes(raw).decode('utf-8'))
        except ValueError as exc:
            raise AdminBoundaryError('%s returned invalid JSON: %s' % (url, exc)) from exc
    elif isinstance(raw, str):
        try:
            payload = json.loads(raw)
        except ValueError as exc:
            raise AdminBoundaryError('%s returned invalid JSON: %s' % (url, exc)) from exc
    else:
        raise AdminBoundaryError('%s fetcher returned %s, expected a dict/str/bytes'
                                 % (url, type(raw).__name__))
    return payload


def _fetch_json(url, fetcher=None, timeout=HTTP_TIMEOUT, max_retries=HTTP_MAX_RETRIES,
                sleep_fn=time.sleep):
    attempts = max_retries + 1
    last_error = None
    for attempt in range(attempts):
        try:
            raw = fetcher(url, timeout=timeout) if fetcher is not None else _default_fetcher(url, timeout)
            payload = _coerce_payload(raw, url)
            _validate_feature_collection(payload, url)
            return payload
        except Exception as exc:  # retry every fetch/parse failure except interrupts
            last_error = exc
            if attempt + 1 < attempts:
                sleep_fn(HTTP_BACKOFF_SECONDS * (2 ** attempt))
    raise AdminBoundaryError('failed to fetch %s after %d attempt(s): %s'
                             % (url, attempts, last_error))


# ----------------------------------------------------------------------------------------------
# GeoJSON helpers
# ----------------------------------------------------------------------------------------------
def _validate_feature_collection(payload, origin):
    if not isinstance(payload, dict):
        raise AdminBoundaryError('%s did not return a JSON object' % origin)
    if payload.get('type') != 'FeatureCollection':
        raise AdminBoundaryError('%s is not a GeoJSON FeatureCollection (type=%r)'
                                 % (origin, payload.get('type')))
    features = payload.get('features')
    if not isinstance(features, list) or not features:
        raise AdminBoundaryError('%s contains no boundary features' % origin)


def _load_geojson_file(path, origin=None):
    """Read a GeoJSON file; a bare Feature is wrapped into a FeatureCollection."""
    source = Path(path)
    try:
        text = source.read_text(encoding='utf-8-sig')
    except OSError as exc:
        raise AdminBoundaryError('cannot read %s: %s' % (origin or source, exc)) from exc
    try:
        payload = json.loads(text)
    except ValueError as exc:
        raise AdminBoundaryError('%s is not valid JSON: %s' % (origin or source, exc)) from exc
    if isinstance(payload, dict) and payload.get('type') == 'Feature':
        payload = {'type': 'FeatureCollection', 'features': [payload]}
    _validate_feature_collection(payload, str(origin or source))
    return payload


def _iter_positions(geometry):
    if not isinstance(geometry, dict):
        return
    if geometry.get('type') == 'GeometryCollection':
        for child in geometry.get('geometries') or []:
            for position in _iter_positions(child):
                yield position
        return
    stack = [geometry.get('coordinates')]
    while stack:
        current = stack.pop()
        if isinstance(current, (list, tuple)):
            if current and all(isinstance(value, numbers.Real) and not isinstance(value, bool)
                               for value in current[:2]):
                yield current
            else:
                stack.extend(current)


def geojson_bbox(payload):
    """Return ``[minx, miny, maxx, maxy]`` in WGS84 for a FeatureCollection, or None."""
    min_x = min_y = math.inf
    max_x = max_y = -math.inf
    found = False
    for feature in payload.get('features') or []:
        for position in _iter_positions((feature or {}).get('geometry')):
            if len(position) < 2:
                continue
            x, y = float(position[0]), float(position[1])
            if not (math.isfinite(x) and math.isfinite(y)):
                continue
            found = True
            min_x, min_y = min(min_x, x), min(min_y, y)
            max_x, max_y = max(max_x, x), max(max_y, y)
    if not found:
        return None
    return [round(min_x, 6), round(min_y, 6), round(max_x, 6), round(max_y, 6)]


def _feature_properties(payload, adcode=None):
    """Properties of the feature that matches ``adcode``, else of the first feature."""
    wanted = _as_adcode(adcode)
    fallback = None
    for feature in payload.get('features') or []:
        properties = (feature or {}).get('properties') or {}
        if not isinstance(properties, dict):
            continue
        if fallback is None:
            fallback = properties
        if wanted is not None and _as_adcode(properties.get('adcode')) == wanted:
            return properties
    return fallback or {}


def _region_identity(payload, adcode, region):
    """Resolve the display name and level for ``adcode`` without stealing a child feature's identity.

    Real DataV ``<adcode>_full.json`` files only contain child districts (e.g. ``620000_full.json``
    contains Lanzhou ``620100`` .. Gannan ``623000`` without a parent ``620000`` feature).  When
    the matched feature carries a different adcode, keep the queried region's own name and level.
    """
    wanted = _as_adcode(adcode)
    properties = _feature_properties(payload, wanted)
    prop_adcode = _as_adcode(properties.get('adcode'))
    props_match_target = (wanted is None) or (prop_adcode is None) or (prop_adcode == wanted)
    prop_name = str(properties.get('name') or '').strip() if props_match_target else ''
    prop_level = str(properties.get('level') or '').strip() if props_match_target else ''
    name = prop_name or (region or {}).get('name') or (_ADCODE_TO_NAME.get(wanted) if wanted else None)
    level = prop_level or (region or {}).get('level') or infer_level(wanted)
    return name, level


def _sub_districts(payload, adcode):
    """Child district summaries (name / adcode / level), excluding the queried region itself."""
    wanted = _as_adcode(adcode)
    seen = set()
    children = []
    for feature in payload.get('features') or []:
        properties = (feature or {}).get('properties') or {}
        child = _as_adcode(properties.get('adcode'))
        if child is None or child == wanted or child in seen:
            continue
        seen.add(child)
        name = str(properties.get('name') or '').strip()
        if not name:
            continue
        children.append({'name': name, 'adcode': int(child),
                         'level': properties.get('level') or infer_level(child)})
    children.sort(key=lambda item: item['adcode'])
    return children


# ----------------------------------------------------------------------------------------------
# GDAL-backed vector export (imported lazily)
# ----------------------------------------------------------------------------------------------
def _import_ogr_osr():
    try:
        from osgeo import ogr, osr
    except ImportError as exc:
        raise AdminBoundaryError(
            'Shapefile/GeoPackage output and projected outputs need osgeo.ogr/osr (the ArcGIS Pro '
            'Python ships GDAL); it is not importable here (%s). Use output_format="geojson" with '
            'target_crs="EPSG:4326" for a dependency-free path.' % exc) from exc
    if ogr is None or osr is None:
        raise AdminBoundaryError('osgeo.ogr/osr imported as None; the GDAL bindings are broken')
    return ogr, osr


def _make_srs(osr, definition):
    srs = osr.SpatialReference()
    try:
        srs.SetFromUserInput(definition)
    except Exception as exc:
        raise AdminBoundaryError('cannot build CRS %r: %s' % (definition, exc)) from exc
    if hasattr(osr, 'OAMS_TRADITIONAL_GIS_ORDER'):
        srs.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
    return srs


def _crs_definition(token):
    if token == ALBERS_LABEL:
        return CHINA_ALBERS_PROJ
    if token == LCC_LABEL:
        return ASIA_LCC_PROJ
    return token


def _crs_slug(token):
    if token == WGS84:
        return 'wgs84'
    if token == CGCS2000:
        return 'cgcs2000'
    if token == ALBERS_LABEL:
        return 'albers'
    if token == LCC_LABEL:
        return 'lcc'
    match = re.fullmatch(r'(?i)epsg:(\d+)', token)
    if match:
        return 'epsg%s' % match.group(1)
    return 'custom'


def _reproject_payload(payload, token):
    """Reproject every geometry in a GeoJSON payload in place (copy) through OGR."""
    ogr, osr = _import_ogr_osr()
    ogr.UseExceptions()
    source_srs = _make_srs(osr, WGS84)
    target_srs = _make_srs(osr, _crs_definition(token))
    transform = osr.CoordinateTransformation(source_srs, target_srs)
    result = dict(payload)
    features = []
    for feature in payload.get('features') or []:
        copied = dict(feature)
        geometry = (feature or {}).get('geometry')
        if geometry:
            geometry_object = ogr.CreateGeometryFromJson(json.dumps(geometry))
            if geometry_object is not None:
                geometry_object.Transform(transform)
                copied['geometry'] = json.loads(geometry_object.ExportToJson())
        features.append(copied)
    result['features'] = features
    return result


def _list_field_types(ogr):
    names = ('OFTIntegerList', 'OFTInteger64List', 'OFTRealList', 'OFTStringList',
             'OFTWideStringList')
    return tuple(getattr(ogr, name) for name in names if hasattr(ogr, name))


def _shapefile_field_name(name, used):
    cleaned = re.sub(r'[^0-9A-Za-z_]', '_', str(name or 'field'))
    if not cleaned or cleaned[0].isdigit():
        cleaned = 'f_' + cleaned
    cleaned = cleaned[:10]
    candidate = cleaned
    index = 1
    while candidate.lower() in used:
        suffix = '_%d' % index
        candidate = cleaned[:10 - len(suffix)] + suffix
        index += 1
    used.add(candidate.lower())
    return candidate


def _copy_layer(ogr, source_layer, target_layer, transform, sanitize_fields):
    """Copy fields and features from one OGR layer to another (geometry optionally transformed)."""
    source_defn = source_layer.GetLayerDefn()
    list_types = _list_field_types(ogr)
    used = set()
    field_map = []
    for index in range(source_defn.GetFieldCount()):
        source_field = source_defn.GetFieldDefn(index)
        source_type = source_field.GetType()
        target_name = _shapefile_field_name(source_field.GetName(), used) \
            if sanitize_fields else source_field.GetName()
        as_json = source_type in list_types
        if as_json:
            target_field = ogr.FieldDefn(target_name, ogr.OFTString)
            target_field.SetWidth(254)
        else:
            target_field = ogr.FieldDefn(target_name, source_type)
            if source_type == ogr.OFTString:
                target_field.SetWidth(254)
        target_layer.CreateField(target_field)
        field_map.append((index, target_name, as_json))

    for feature in source_layer:
        geometry = feature.GetGeometryRef()
        clone = geometry.Clone() if geometry is not None else None
        if clone is not None and transform is not None:
            clone.Transform(transform)
        target_feature = ogr.Feature(target_layer.GetLayerDefn())
        if clone is not None:
            target_feature.SetGeometry(clone)
        for index, target_name, as_json in field_map:
            try:
                if not feature.IsFieldSetAndNotNull(index):
                    continue
            except AttributeError:
                pass
            value = feature.GetField(index)
            if as_json and value is not None:
                value = json.dumps(value, ensure_ascii=False)
            target_feature.SetField(target_name, value)
        target_layer.CreateFeature(target_feature)


def _promote_outputs(temporary, target):
    """Move a written dataset (and Shapefile sidecars) from its temp stem to the final stem."""
    directory = Path(target).parent
    temp_stem = Path(temporary).stem
    final_stem = Path(target).stem
    for path in sorted(directory.glob(temp_stem + '.*')):
        final = directory / (final_stem + path.name[len(temp_stem):])
        if final.exists():
            final.unlink()
        os.replace(str(path), str(final))


def _local_to_geojson(local_path, derived_path, warnings):
    """Convert a local Shapefile/GeoPackage to a WGS84 GeoJSON on disk (GDAL required)."""
    ogr, osr = _import_ogr_osr()
    ogr.UseExceptions()
    source = ogr.Open(str(local_path), 0)
    if source is None:
        raise AdminBoundaryError('OGR cannot open local boundary %s' % local_path)
    try:
        source_layer = source.GetLayer(0)
        if source_layer is None:
            raise AdminBoundaryError('local boundary %s has no vector layer' % local_path)
        source_srs = source_layer.GetSpatialRef()
        if source_srs is None:
            warnings.append('local file %s has no .prj; assuming EPSG:4326' % Path(local_path).name)
            source_srs = _make_srs(osr, WGS84)
        else:
            source_srs.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
        target_srs = _make_srs(osr, WGS84)
        transform = None
        try:
            if not source_srs.IsSame(target_srs):
                transform = osr.CoordinateTransformation(source_srs, target_srs)
        except Exception:
            transform = osr.CoordinateTransformation(source_srs, target_srs)

        derived = Path(derived_path)
        derived.parent.mkdir(parents=True, exist_ok=True)
        temporary = derived.parent / ('.%s.%s.tmp.geojson'
                                      % (derived.stem, uuid.uuid4().hex[:8]))
        driver = ogr.GetDriverByName('GeoJSON')
        if driver is None:
            raise AdminBoundaryError('the GDAL GeoJSON driver is not available')
        dataset = driver.CreateDataSource(str(temporary))
        if dataset is None:
            raise AdminBoundaryError('cannot create %s' % temporary)
        try:
            target_layer = dataset.CreateLayer('boundary', target_srs, ogr.wkbUnknown)
            _copy_layer(ogr, source_layer, target_layer, transform, sanitize_fields=False)
            dataset = None
        except Exception:
            dataset = None
            _unlink(temporary)
            raise
        os.replace(str(temporary), str(derived))
    finally:
        source = None
    return Path(derived_path)


def _write_ogr_dataset(payload, target, output_format, crs_token, layer_name):
    """Write a payload as Shapefile/GeoPackage, reprojecting through OGR."""
    ogr, osr = _import_ogr_osr()
    ogr.UseExceptions()
    target = Path(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    staging_geojson = target.parent / ('.geocarto_admin_src_%s.geojson' % uuid.uuid4().hex)
    temporary = target.parent / ('.geocarto_admin_out_%s%s' % (uuid.uuid4().hex, target.suffix))
    source = None
    try:
        _atomic_write_text(staging_geojson, _dumps(payload))
        source = ogr.Open(str(staging_geojson), 0)
        if source is None:
            raise AdminBoundaryError('OGR cannot reopen the staged GeoJSON for %s' % target)
        source_layer = source.GetLayer(0)
        source_srs = _make_srs(osr, WGS84)
        target_srs = _make_srs(osr, _crs_definition(crs_token))
        transform = None
        if crs_token != WGS84:
            transform = osr.CoordinateTransformation(source_srs, target_srs)

        driver_name = 'ESRI Shapefile' if output_format == 'shapefile' else 'GPKG'
        driver = ogr.GetDriverByName(driver_name)
        if driver is None:
            raise AdminBoundaryError('the GDAL %s driver is not available' % driver_name)
        if temporary.exists():
            driver.DeleteDataSource(str(temporary))
        options = ['ENCODING=UTF-8'] if output_format == 'shapefile' else []
        dataset = driver.CreateDataSource(str(temporary))
        if dataset is None:
            raise AdminBoundaryError('cannot create %s' % temporary)
        try:
            target_layer = dataset.CreateLayer(layer_name, target_srs, ogr.wkbUnknown, options)
            if target_layer is None:
                raise AdminBoundaryError('cannot create layer %r in %s' % (layer_name, temporary))
            _copy_layer(ogr, source_layer, target_layer,
                        transform, sanitize_fields=(output_format == 'shapefile'))
            dataset = None
        except Exception:
            dataset = None
            raise
        source = None
        _promote_outputs(temporary, target)
    finally:
        source = None
        _unlink(staging_geojson)
        for leftover in target.parent.glob(Path(temporary).stem + '.*'):
            _unlink(leftover)


# ----------------------------------------------------------------------------------------------
# Public entry point
# ----------------------------------------------------------------------------------------------
def _same_file(left, right):
    try:
        return os.path.normcase(str(Path(left).resolve())) == \
            os.path.normcase(str(Path(right).resolve()))
    except OSError:
        return False


def _output_stem(adcode, include_sub_districts, local_source):
    if local_source is not None:
        return Path(local_source).stem + '_boundary'
    return '%s%s' % (adcode, '_full' if include_sub_districts else '')


def _resolve_output_path(output_path, output_format, crs_token, geojson_path, cache_root,
                         adcode, include_sub_districts, local_source):
    suffix = OUTPUT_SUFFIXES[output_format]
    slug = _crs_slug(crs_token)
    stem = _output_stem(adcode, include_sub_districts, local_source)
    if output_path is not None:
        target = Path(output_path).expanduser()
        if target.is_dir():
            if output_format == 'geojson' and crs_token == WGS84:
                target = target / (stem + '.geojson')
            else:
                target = target / (stem + '_' + slug + suffix)
        if target.suffix == '':
            target = target.with_name(target.name + suffix)
        elif target.suffix.lower() not in FORMAT_SUFFIXES[output_format]:
            raise AdminBoundaryError('output_path %r does not match output_format %r'
                                     % (str(target), output_format))
        return target
    if output_format == 'geojson' and crs_token == WGS84:
        return Path(geojson_path)
    base = Path(local_source).parent if local_source is not None else Path(cache_root)
    if output_format == 'geojson':
        return base / (stem + '_' + slug + '.geojson')
    return base / (stem + '_' + slug + suffix)


def _deliver(payload, output_format, crs_token, output_path, geojson_path, cache_root,
             adcode, include_sub_districts, local_source, warnings):
    """Materialize the requested output and return ``(geojson_path, output_path, crs_applied)``."""
    crs_applied = True
    final_payload = payload
    if output_format == 'geojson':
        if crs_token == CGCS2000:
            try:
                final_payload = _reproject_payload(payload, crs_token)
            except AdminBoundaryError as exc:
                crs_applied = False
                warnings.append('CGCS2000 datum transformation skipped (%s); coordinates remain in '
                                'the WGS84 degree frame (sub-metre difference for Chinese academic '
                                'maps)' % exc)
        elif crs_token != WGS84:
            final_payload = _reproject_payload(payload, crs_token)
    # Shapefile/GeoPackage outputs are reprojected inside _write_ogr_dataset from the WGS84 payload.

    target = _resolve_output_path(output_path, output_format, crs_token, geojson_path, cache_root,
                                  adcode, include_sub_districts, local_source)
    if output_path is not None and local_source is not None \
            and _same_file(target, local_source):
        raise AdminBoundaryError('output_path must differ from the input local_path (%s)'
                                 % local_source)
    if output_format == 'geojson':
        if not _same_file(target, geojson_path):
            _atomic_write_text(target, _dumps(final_payload))
    else:
        layer_name = 'admin_%s' % adcode if adcode else 'admin_boundary'
        _write_ogr_dataset(final_payload, target, output_format, crs_token, layer_name)
    return Path(geojson_path), target, crs_applied


def fetch_admin_boundary(query, include_sub_districts=False, output_format='geojson',
                         target_crs='EPSG:4326', output_path=None, local_path=None,
                         cache_dir=None, fetcher=None, timeout=HTTP_TIMEOUT,
                         max_retries=HTTP_MAX_RETRIES, sleep_fn=time.sleep):
    """Fetch one Chinese administrative boundary with the explicit-local -> cache -> DataV chain.

    Parameters
    ----------
    query:
        Chinese name ("甘肃省", "杭州", "杭州市西湖区") or an explicit 6-digit adcode ("620100").
    include_sub_districts:
        Download/read ``<adcode>_full.json`` so ``sub_districts`` lists the child units.
    output_format:
        ``'geojson'`` (default), ``'shapefile'``/``'shp'`` or ``'gpkg'``.
    target_crs:
        ``'EPSG:4326'``, ``'CGCS2000'``, ``'Albers'``, ``'LCC'`` or any EPSG/PROJ4/WKT definition.
    output_path:
        Destination file (or directory); by default the cache file itself is returned for
        WGS84 GeoJSON and a CRS-suffixed file is written for projected/Shapefile/GPKG outputs.
    local_path:
        Explicit user file (``.geojson``/``.json``/``.shp``/``.gpkg``); bypasses cache and network.
    cache_dir:
        Override ``~/.geocarto_pro/cache/admin_boundaries``.
    fetcher:
        ``callable(url, timeout=...) -> dict | str | bytes`` used instead of the default HTTP client
        (fully offline unit tests).

    Returns
    -------
    dict
        JSON-serializable summary containing ``ok``, ``status``
        (``local_explicit``/``cache_hit``/``remote_fetched``), ``source``, ``adcode``, ``name``,
        ``level``, ``feature_count``, ``bbox_wgs84``, ``crs``, ``output_format``,
        ``geojson_path``, ``output_path`` and ``sub_districts``.
    """
    started = time.time()
    if not isinstance(include_sub_districts, bool):
        raise AdminBoundaryError('include_sub_districts must be a boolean')
    if not isinstance(max_retries, numbers.Integral) or isinstance(max_retries, bool) \
            or int(max_retries) < 0:
        raise AdminBoundaryError('max_retries must be a non-negative integer')
    output_format = normalize_output_format(output_format)
    crs_token = normalize_target_crs(target_crs)
    cache_root = _cache_root(cache_dir)
    warnings = []

    if local_path is not None and (query is None or (isinstance(query, str) and not query.strip())):
        query = None
    if local_path is None and query is None:
        raise AdminBoundaryError('query is required when local_path is not provided')

    local_source = None
    adcode = None
    name = None
    level = None
    region = {}
    cache_file = None

    if local_path is not None:
        local_source = Path(local_path).expanduser()
        if not local_source.is_file():
            raise AdminBoundaryError('local_path does not exist or is not a file: %s' % local_source)
        suffix = local_source.suffix.lower()
        if suffix not in SUPPORTED_LOCAL_SUFFIXES:
            raise AdminBoundaryError('unsupported local boundary %r (expected %s)'
                                     % (local_source.suffix, ', '.join(SUPPORTED_LOCAL_SUFFIXES)))
        if suffix in ('.geojson', '.json'):
            geojson_path = local_source
            payload = _load_geojson_file(local_source)
        else:
            derived = cache_root / 'derived' / ('%s_%s.geojson'
                                                % (local_source.stem,
                                                   hashlib.sha1(str(local_source.resolve())
                                                                .encode('utf-8')).hexdigest()[:10]))
            geojson_path = _local_to_geojson(local_source, derived, warnings)
            payload = _load_geojson_file(geojson_path)
        status = 'local_explicit'
        source = str(local_source)

        if query is not None:
            try:
                region = resolve_region(query, cache_dir=cache_root)
            except AdminBoundaryError:
                region = {}
        properties = _feature_properties(payload, region.get('adcode'))
        adcode = _as_adcode(properties.get('adcode')) or region.get('adcode')
        if adcode is None:
            match = _STEM_ADCODE_RE.search(local_source.stem)
            adcode = match.group(1) if match else None
        name, level = _region_identity(payload, adcode, region)
    else:
        region = resolve_region(query, cache_dir=cache_root)
        adcode = region['adcode']
        cache_file = _cache_file(cache_root, adcode, include_sub_districts)
        payload = None
        if cache_file.is_file():
            try:
                payload = _load_geojson_file(cache_file)
            except AdminBoundaryError:
                payload = None  # corrupted cache: overwrite it with a fresh download
        if payload is not None:
            status = 'cache_hit'
            source = str(cache_file)
        else:
            url = build_boundary_url(adcode, include_sub_districts)
            payload = _fetch_json(url, fetcher=fetcher, timeout=timeout,
                                  max_retries=int(max_retries), sleep_fn=sleep_fn)
            name, level = _region_identity(payload, adcode, region)
            text = _dumps(payload)
            bbox = geojson_bbox(payload)
            _atomic_write_text(cache_file, text)
            _write_meta(cache_file, adcode, name, level, include_sub_districts, url, text,
                        payload, bbox)
            _harvest_name_index(cache_root, payload)
            status = 'remote_fetched'
            source = url

        geojson_path = cache_file
        name, level = _region_identity(payload, adcode, region)

    bbox = geojson_bbox(payload)
    sub_districts = _sub_districts(payload, adcode) if include_sub_districts else []
    geojson_path, target, crs_applied = _deliver(
        payload, output_format, crs_token, output_path, geojson_path, cache_root,
        adcode, include_sub_districts, local_source, warnings)

    result = {
        'ok': True,
        'status': status,
        'source': source,
        'adcode': int(adcode) if adcode is not None else None,
        'name': name,
        'level': level,
        'include_sub_districts': include_sub_districts,
        'feature_count': len(payload.get('features') or []),
        'bbox_wgs84': bbox,
        'crs': crs_token,
        'crs_applied': crs_applied,
        'crs_definition': _crs_definition(crs_token),
        'output_format': output_format,
        'geojson_path': str(geojson_path),
        'output_path': str(target),
        'sub_districts': sub_districts,
        'cache_dir': str(cache_root),
        'cache_file': str(cache_file) if cache_file is not None else None,
        'warnings': warnings,
        'elapsed_ms': int(round((time.time() - started) * 1000)),
    }
    return result


# ----------------------------------------------------------------------------------------------
# MCP tool contract (registered by the hub in scripts/mcp_server.py)
# ----------------------------------------------------------------------------------------------
FETCH_ADMIN_BOUNDARY_TOOL_SCHEMA = {
    'name': 'fetch_admin_boundary',
    'description': (
        'Fetch Chinese province/city/county study-area boundaries without a VPN. Resolution order: '
        'explicit local_path (.geojson/.json/.shp/.gpkg) -> deterministic local cache -> Aliyun '
        'DataV GeoAtlas (geo.datav.aliyun.com). Resolves Chinese names, short forms and 6-digit '
        'adcodes, and exports GeoJSON (no GDAL needed), Shapefile or GeoPackage in WGS84, '
        'CGCS2000, China Albers or Asia LCC. Use this whenever a cartography request has no '
        'study-area boundary yet.'
    ),
    'inputSchema': {
        'type': 'object',
        'properties': {
            'query': {
                'type': 'string',
                'minLength': 1,
                'description': 'Chinese region name ("甘肃省", "杭州市", "杭州") or a 6-digit '
                               'adcode ("620100").',
            },
            'include_sub_districts': {
                'type': 'boolean',
                'default': False,
                'description': 'Fetch <adcode>_full.json so sub_districts lists the child units.',
            },
            'output_format': {
                'type': 'string',
                'enum': list(OUTPUT_FORMATS),
                'default': 'geojson',
                'description': 'geojson works without GDAL; shapefile/gpkg need osgeo.ogr.',
            },
            'target_crs': {
                'type': 'string',
                'default': 'EPSG:4326',
                'description': 'EPSG:4326, CGCS2000, Albers, LCC, an EPSG code or a PROJ4 string.',
            },
            'output_path': {
                'type': 'string',
                'description': 'Optional destination file or directory.',
            },
            'local_path': {
                'type': 'string',
                'description': 'Explicit user-supplied boundary file; bypasses cache and network.',
            },
            'cache_dir': {
                'type': 'string',
                'description': 'Override the default ~/.geocarto_pro/cache/admin_boundaries.',
            },
        },
        'required': ['query'],
        'additionalProperties': False,
    },
}
