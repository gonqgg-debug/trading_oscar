import os
from dotenv import load_dotenv
load_dotenv()
from py_clob_client import ClobClient
client = ClobClient('https://clob.polymarket.com', chain_id=137, key=os.getenv('POLY_PRIVATE_KEY'), signature_type=2)
client.set_api_creds(client.derive_api_key())
markets = client.get_markets(next_cursor='MA==')
data = markets.get('data', [])
accepting = [m for m in data if m.get('accepting_orders', False)]
print('Accepting orders:', len(accepting))
if accepting:
    print('Sample:', accepting[0].get('question','')[:60])
