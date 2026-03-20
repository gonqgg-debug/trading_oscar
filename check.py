import os
from dotenv import load_dotenv
load_dotenv()
from py_clob_client import ClobClient
client = ClobClient('https://clob.polymarket.com', chain_id=137, key=os.getenv('POLY_PRIVATE_KEY'), signature_type=2)
client.set_api_creds(client.derive_api_key())
markets = client.get_markets(next_cursor='MA==')
data = markets.get('data', [])
m = data[0]
print('Keys:', list(m.keys()))
print('active:', m.get('active'))
print('closed:', m.get('closed'))
print('enable_order_book:', m.get('enable_order_book'))
print('question:', m.get('question','')[:50])
