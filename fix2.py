content = open('skills/market_scanner/market_scanner.py').read()
old = "if closed or not active:"
new = "if not m.get('accepting_orders', False):"
content = content.replace(old, new)
open('skills/market_scanner/market_scanner.py', 'w').write(content)
print("Fixed!")
