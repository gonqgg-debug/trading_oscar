import os
from dotenv import load_dotenv
load_dotenv()
from py_clob_client import ClobClient
client = ClobClient('https://clob.polymarket.com', chain_id=137, key=os.getenv('POLY_PRIVATE_KEY'), signature_type=2)
client.set_api_creds(client.derive_api_key())
markets = client.get_markets(next_cursor='MA==')
data = markets.get('data', [])
active = [m for m in data if not m.get('closed', True) and m.get('active', False)]
print('Total:', len(data), '| Active/open:', len(active))
if active:
    m = active[0]
    print('Sample:', m.get('question','')[:60])
