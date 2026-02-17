from bs4 import BeautifulSoup
import pandas as pd
import re
import requests
from datetime import datetime
import json
from requests.exceptions import Timeout, SSLError, RequestException
from urllib.parse import urlparse, parse_qsl, urlencode, urlunparse, quote_plus
import urllib3

DEFAULT_HEADERS = {
    'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36',
    'Accept': 'application/json, text/plain, */*',
}


def as_number(value):
    if value in (None, '', '-', 'null'):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip()
    text = re.sub(r'[^\d.,]', '', text)
    if not text:
        return None
    if ',' in text and '.' in text:
        text = text.replace('.', '').replace(',', '.')
    elif ',' in text:
        text = text.replace(',', '.')
    try:
        return float(text)
    except ValueError:
        return None


def to_int(value, default=0):
    number = as_number(value)
    return int(number) if number is not None else default


def parse_sales_count(text):
    if not text:
        return 0

    cleaned = text.lower().replace('terjual', '').strip()
    match = re.search(r'([\d.,]+)\s*(rb|jt)?', cleaned)
    if not match:
        digits = re.sub(r'[^\d]', '', cleaned)
        return int(digits) if digits else 0

    value = match.group(1).replace('.', '').replace(',', '.')
    try:
        number = float(value)
    except ValueError:
        return 0

    suffix = match.group(2)
    if suffix == 'rb':
        number *= 1_000
    elif suffix == 'jt':
        number *= 1_000_000

    return int(number)


def resolve_cache_ref(cache, field):
    if isinstance(field, dict) and field.get('type') == 'id' and field.get('id'):
        return cache.get(field['id'], {})
    return field if isinstance(field, dict) else {}


def extract_products_from_cache(html, shop_name):
    cache_match = re.search(r'window\.__cache=(\{.*?\});\s*</script>', html, flags=re.DOTALL)
    if not cache_match:
        return []

    try:
        cache = json.loads(cache_match.group(1))
    except json.JSONDecodeError:
        return []

    products = []
    seen_ids = set()
    product_key_pattern = re.compile(r'^\$ROOT_QUERY\.GetShopProduct\(.*\)\.data\.\d+$')

    for key, item in cache.items():
        if not product_key_pattern.match(key):
            continue
        if not isinstance(item, dict):
            continue

        name = item.get('name')
        product_id = item.get('product_id')
        product_url = item.get('product_url')
        if not name or not product_url:
            continue
        if product_id and product_id in seen_ids:
            continue

        price_data = resolve_cache_ref(cache, item.get('price'))
        price_text = price_data.get('text_idr', '')
        price_digits = re.sub(r'[^\d]', '', price_text)
        if not price_digits:
            continue
        price = int(price_digits)

        stats_data = resolve_cache_ref(cache, item.get('stats'))
        rating = None
        avg_rating = stats_data.get('averageRating')
        if avg_rating not in (None, ''):
            try:
                rating = float(str(avg_rating).replace(',', '.'))
            except ValueError:
                rating = None

        sales = 0
        label_groups = item.get('label_groups', [])
        if isinstance(label_groups, list):
            for label_ref in label_groups:
                label = resolve_cache_ref(cache, label_ref)
                if label.get('position') == 'ri_product_credibility':
                    sales = parse_sales_count(label.get('title', ''))
                    break

        image_data = resolve_cache_ref(cache, item.get('primary_image'))
        image_url = image_data.get('original') or image_data.get('thumbnail')

        products.append(
            {
                'shop': shop_name,
                'product_id': product_id,
                'name': name,
                'price': price,
                'rating': rating,
                'sales': sales,
                'url': product_url,
                'image_url': image_url,
            }
        )

        if product_id:
            seen_ids.add(product_id)

    return products


def iter_values(obj):
    if isinstance(obj, dict):
        for key, value in obj.items():
            yield key, value
            yield from iter_values(value)
    elif isinstance(obj, list):
        for item in obj:
            yield from iter_values(item)


def find_first_value(obj, keys):
    keys = {k.lower() for k in keys}
    for key, value in iter_values(obj):
        if isinstance(key, str) and key.lower() in keys and value not in (None, '', [], {}):
            return value
    return None


def extract_json_ld_product(soup):
    scripts = soup.find_all('script', {'type': 'application/ld+json'})
    for script in scripts:
        raw = script.string or script.get_text(strip=True)
        if not raw:
            continue
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            continue

        items = payload if isinstance(payload, list) else [payload]
        for item in items:
            if not isinstance(item, dict):
                continue
            item_type = str(item.get('@type', '')).lower()
            if item_type == 'product':
                return item
            graph = item.get('@graph')
            if isinstance(graph, list):
                for node in graph:
                    if isinstance(node, dict) and str(node.get('@type', '')).lower() == 'product':
                        return node
    return {}


def extract_next_data_json(html):
    next_data_match = re.search(r'<script id="__NEXT_DATA__" type="application/json">(.*?)</script>', html, flags=re.DOTALL)
    if not next_data_match:
        return {}
    try:
        return json.loads(next_data_match.group(1))
    except json.JSONDecodeError:
        return {}


def normalize_condition(value):
    text = str(value or '').strip().lower()
    if not text:
        return 'Baru'
    if 'newcondition' in text or text in {'new', 'baru'}:
        return 'Baru'
    if 'usedcondition' in text or text in {'used', 'bekas'}:
        return 'Bekas'
    return str(value).strip().title()


def parse_product_detail(product_url, session):
    if not product_url:
        return {}

    max_retries = 2
    for attempt in range(1, max_retries + 1):
        try:
            response = session.get(product_url, headers=DEFAULT_HEADERS, timeout=30, verify=False)
            response.raise_for_status()
            html = response.text
            soup = BeautifulSoup(html, 'html.parser')
            json_ld = extract_json_ld_product(soup)
            next_data = extract_next_data_json(html)

            breadcrumbs = [crumb.get_text(strip=True) for crumb in soup.select('nav a[data-testid="lblPDPFooterKategori"]') if crumb.get_text(strip=True)]
            category = ' > '.join(breadcrumbs) if breadcrumbs else (
                json_ld.get('category')
                or find_first_value(next_data, {'categoryName', 'breadcrumb', 'categories'})
                or ''
            )

            offers = json_ld.get('offers') if isinstance(json_ld, dict) else None
            if isinstance(offers, list):
                offers = offers[0] if offers else {}
            if not isinstance(offers, dict):
                offers = {}

            image_value = json_ld.get('image', []) if isinstance(json_ld, dict) else []
            if isinstance(image_value, str):
                images = [image_value]
            elif isinstance(image_value, list):
                images = [img for img in image_value if isinstance(img, str)]
            else:
                images = []

            description = (
                json_ld.get('description')
                or find_first_value(next_data, {'description', 'shortDescription'})
                or ''
            )

            detail = {
                'detail_name': json_ld.get('name') if isinstance(json_ld, dict) else '',
                'detail_description': description.strip() if isinstance(description, str) else '',
                'detail_category': category if isinstance(category, str) else str(category),
                'detail_stock': to_int(offers.get('inventoryLevel'), default=0) or to_int(find_first_value(next_data, {'stock', 'stockValue', 'totalStock'}), default=0),
                'detail_weight_gram': to_int(find_first_value(next_data, {'weight', 'weightGram', 'weightInGram'}), default=0),
                'detail_min_order': to_int(find_first_value(next_data, {'minimumOrder', 'minOrder', 'minimum_order'}), default=1) or 1,
                'detail_condition': normalize_condition(
                    offers.get('itemCondition') or find_first_value(next_data, {'condition', 'itemCondition'})
                ),
                'detail_sku': (
                    json_ld.get('sku')
                    or json_ld.get('mpn')
                    or find_first_value(next_data, {'sku', 'sellerSku', 'productSku'})
                    or ''
                ),
                'detail_price': to_int(offers.get('price'), default=0) or to_int(find_first_value(next_data, {'price', 'finalPrice'}), default=0),
                'detail_images': images,
            }
            return detail
        except (SSLError, Timeout, RequestException):
            if attempt == max_retries:
                return {}
            continue

    return {}


def enrich_products_with_details(products):
    if not products:
        return products

    print('>>>>>> ENRICHMENT: scraping product detail pages')
    session = requests.Session()
    cache = {}

    for idx, item in enumerate(products, 1):
        product_url = item.get('url')
        if not product_url:
            continue

        if product_url not in cache:
            cache[product_url] = parse_product_detail(product_url, session)
        detail = cache.get(product_url, {})

        if detail:
            item.update(detail)
            if detail.get('detail_price') and not item.get('price'):
                item['price'] = detail['detail_price']
            if detail.get('detail_name'):
                item['name'] = detail['detail_name']
            if detail.get('detail_images'):
                item['image_url'] = detail['detail_images'][0]

        if idx % 10 == 0 or idx == len(products):
            print(f'>>>>>> ENRICHMENT: {idx}/{len(products)} done')

    return products


def parse_tokopedia_html(url):
    max_retries = 2
    for attempt in range(1, max_retries + 1):
        try:
            response = requests.get(url, headers=DEFAULT_HEADERS, timeout=30, verify=False)
            response.raise_for_status()
            shop_name = get_shop_name(url)
            products = extract_products_from_cache(response.text, shop_name)
            if products:
                print(f"Parsed {len(products)} products from page cache payload")
                return products

            soup = BeautifulSoup(response.text, 'html.parser')
            products = []

            # Find all product containers
            product_containers = soup.find_all('div', class_='css-1sn1xa2')

            for container in product_containers:
                try:
                    # Extract product name
                    name_elem = container.find('div', {'class': 'prd_link-product-name'})
                    if not name_elem:
                        continue
                    name = name_elem.text.strip()

                    # Extract price and convert to number
                    price_elem = container.find('div', {'class': 'prd_link-product-price'})
                    if not price_elem:
                        continue
                    price_text = price_elem.text.strip()
                    price_digits = re.sub(r'[^\d]', '', price_text)
                    if not price_digits:
                        continue
                    price = int(price_digits)

                    # Extract rating
                    rating_elem = container.find('span', {'class': 'prd_rating-average-text'})
                    rating = float(rating_elem.text.strip()) if rating_elem else None

                    # Extract sales count
                    sales_elem = container.find('span', {'class': 'prd_label-integrity'})
                    sales_text = sales_elem.text.strip() if sales_elem else '0'
                    sales = parse_sales_count(sales_text)

                    # Extract product URL
                    url_elem = container.find('a', {'class': 'pcv3__info-content'})
                    product_url = url_elem['href'] if url_elem else None

                    # Extract image URL
                    img_elem = container.find('img', {'class': 'css-1q90pod'})
                    image_url = img_elem['src'] if img_elem else None

                    product = {
                        'shop': shop_name,
                        'product_id': None,
                        'name': name,
                        'price': price,
                        'rating': rating,
                        'sales': sales,
                        'url': product_url,
                        'image_url': image_url,
                    }

                    products.append(product)

                except Exception as e:
                    print(f"Error processing product: {e}")
                    continue

            print(f"Found {len(product_containers)} product containers, parsed {len(products)} products")
            return products
        except SSLError as e:
            print(f"Error connecting to Tokopedia (attempt {attempt}/{max_retries}): {e}")
            continue
        except Timeout as e:
            print(f"Request timed out (attempt {attempt}/{max_retries}): {e}")
            continue
        except RequestException as e:
            print(f"Request failed while parsing products (attempt {attempt}/{max_retries}): {e}")
            continue

    print('Failed to retrieve data after', max_retries, 'attempts.')
    return []


def save_to_formats(df_list, base_filename):
    """Save the data to multiple formats"""
    df_list.to_csv(f'{base_filename}.csv', index=False)
    return True


def get_file_name(keyword):
    now = datetime.now()
    formatted_time = now.strftime('%Y-%m-%d %H.%M.%S')
    return 'tokopedia_products ' + keyword + ' ' + formatted_time


def get_shop_name(url):
    parts = url.split('/')
    shop_part = parts[3]
    shop_name = shop_part.split('?')[0]
    return shop_name


def build_shop_page_url(base_url, page):
    parsed = urlparse(base_url)
    query = dict(parse_qsl(parsed.query, keep_blank_values=True))
    query.pop('page', None)

    base_path = re.sub(r'/page/\d+$', '', parsed.path.rstrip('/'))
    if page > 1:
        page_path = f'{base_path}/page/{page}'
    else:
        page_path = base_path

    return urlunparse(parsed._replace(path=page_path, query=urlencode(query)))


def check_tokopedia_url(shop_url, query):
    max_retries = 3
    for attempt in range(1, max_retries + 1):
        try:
            response = requests.get(shop_url, headers=DEFAULT_HEADERS, timeout=10, verify=False)
            response.raise_for_status()

            html_content = response.text
            occurrences = html_content.count('Beranda')
            final_url = shop_url + query if occurrences <= 0 else shop_url + '/product' + query

            return {
                'final_url': final_url,
                'occurrences': occurrences,
                'status': 'success',
            }
        except SSLError as e:
            print(f"Error connecting to Tokopedia (attempt {attempt}/{max_retries}): {e}")
            continue
        except Timeout as e:
            print(f"Request timed out (attempt {attempt}/{max_retries}): {e}")
            if attempt == max_retries:
                return {
                    'final_url': shop_url + '/product' + query,
                    'occurrences': 0,
                    'status': 'error',
                    'error': str(e),
                }
            continue
        except RequestException as e:
            return {
                'final_url': shop_url + '/product' + query,
                'occurrences': 0,
                'status': 'error',
                'error': str(e),
            }


def build_search_query(keyword):
    cleaned = (keyword or '').strip()
    if cleaned:
        return '?q=' + quote_plus(cleaned) + '&sort=9'
    return '?sort=9'


def scrape_shop_products(shop_url, keyword, max_pages=100):
    query = build_search_query(keyword)
    res = check_tokopedia_url(shop_url, query)
    base_url = res['final_url']
    print('>>>>>> URL: ' + base_url + '. Status: ' + res['status'])

    if res['status'] != 'success':
        print(f"Skipping parse due to URL check error: {res.get('error', 'unknown error')}")
        return []

    products = []
    seen_product_keys = set()
    for page in range(1, max_pages + 1):
        paged_url = build_shop_page_url(base_url, page)
        print(f'>>>>>> PAGE: {page} ({paged_url})')
        page_products = parse_tokopedia_html(paged_url)

        if not page_products:
            print(f'>>>>>> PAGE: {page} empty, stop pagination')
            break

        new_count = 0
        for item in page_products:
            product_key = item.get('product_id') or item.get('url') or item.get('name')
            if not product_key or product_key in seen_product_keys:
                continue
            seen_product_keys.add(product_key)
            products.append(item)
            new_count += 1

        print(f'>>>>>> PAGE: {page} parsed={len(page_products)} new={new_count}')
        if new_count == 0:
            print(f'>>>>>> PAGE: {page} no new products, stop pagination')
            break

    print(f'>>>>>> SHOP RESULT: {len(products)} unique products from {shop_url}')
    return products


def build_upload_mass_dataframe(df):
    if df.empty:
        return df

    upload_df = pd.DataFrame(
        {
            'Nama Produk': df.get('name', ''),
            'Deskripsi': df.get('detail_description', ''),
            'Kategori': df.get('detail_category', ''),
            'Harga': df.get('price', 0),
            'Stok': df.get('detail_stock', 0),
            'Berat (gram)': df.get('detail_weight_gram', 0),
            'Min Pembelian': df.get('detail_min_order', 1),
            'Kondisi': df.get('detail_condition', 'Baru'),
            'SKU': df.get('detail_sku', ''),
            'URL Produk': df.get('url', ''),
            'URL Gambar Utama': df.get('image_url', ''),
            'URL Gambar Tambahan': df.get('detail_images', []),
            'Nama Toko': df.get('shop', ''),
            'Rating': df.get('rating', None),
            'Terjual': df.get('sales', 0),
        }
    )

    upload_df['URL Gambar Tambahan'] = upload_df['URL Gambar Tambahan'].apply(
        lambda imgs: '|'.join(imgs[1:]) if isinstance(imgs, list) and len(imgs) > 1 else ''
    )
    upload_df['Harga'] = upload_df['Harga'].fillna(0).astype(int)
    upload_df['Stok'] = upload_df['Stok'].fillna(0).astype(int)
    upload_df['Berat (gram)'] = upload_df['Berat (gram)'].fillna(0).astype(int)
    upload_df['Min Pembelian'] = upload_df['Min Pembelian'].fillna(1).astype(int)
    upload_df['Kondisi'] = upload_df['Kondisi'].fillna('Baru')

    return upload_df


def get_urls_from_csv(csv_file='tokopedia_shops.csv'):
    try:
        df = pd.read_csv(csv_file)
        urls = df['url'].tolist()
        urls = [url for url in urls if pd.notna(url)]

        print(f'Successfully extracted {len(urls)} URLs')
        print('\nExtracted URLs:')
        for i, url in enumerate(urls, 1):
            print(f'{i}. {url}')

        return urls

    except FileNotFoundError:
        print(f'Error: The file {csv_file} was not found')
        return []
    except Exception as e:
        print(f'Error: An unexpected error occurred: {e}')
        return []


def get_keyword_from_json(json_file_path):
    try:
        with open(json_file_path, 'r') as file:
            data = json.load(file)
            return data.get('keyword')
    except FileNotFoundError:
        print(f'Error: File {json_file_path} not found')
        return None
    except json.JSONDecodeError:
        print('Error: Invalid JSON format')
        return None


if __name__ == '__main__':
    urllib3.disable_warnings()
    keyword = get_keyword_from_json('config.json')
    shop_urls = get_urls_from_csv()
    records = []

    print('>>>>>> KEYWORD: ' + (keyword or '(all products)'))

    for shop_url in shop_urls:
        products = scrape_shop_products(shop_url, keyword)
        records.extend(products)

    records = enrich_products_with_details(records)

    file_name = get_file_name((keyword or '').strip())
    df = pd.DataFrame(records)

    if df.empty or 'price' not in df.columns:
        print('No product data was parsed. CSV will not be generated.')
    else:
        df = df.sort_values(by='price')
        save_to_formats(df, file_name)
        upload_df = build_upload_mass_dataframe(df)
        upload_df.to_csv(f'{file_name}_upload_mass.csv', index=False)

        print(f'\nTotal products found: {len(df)}')
        print(f"Average price: Rp{df['price'].mean():,.2f}")
        print(f"Price range: Rp{df['price'].min():,} - Rp{df['price'].max():,}")
        print(f"Total sales: {df['sales'].sum()}")
        print(f"Average rating: {df['rating'].mean():.2f}")
        print(f"Upload mass template generated: {file_name}_upload_mass.csv")
