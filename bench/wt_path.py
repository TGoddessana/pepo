import re
import sys

t = open(sys.argv[1]).read()
m = re.search(r'"path"\s*:\s*"([^"]*' + re.escape(sys.argv[2]) + r'[^"]*)"', t)
print(m.group(1) if m else "")
