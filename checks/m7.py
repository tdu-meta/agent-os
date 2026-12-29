"""Read-only MVP source preflight. No model calls, live services or database writes."""
from pathlib import Path
import re, sys
root = Path(sys.argv[1]) if len(sys.argv)>1 else Path(__file__).resolve().parents[1]/'runtime'/'Agent-OS-Runtime'
db = (root/'src/db.rs').read_text()
schema = ((root/'src/schema.sql').read_text() + db + (root/'src/resources.rs').read_text()).lower()
owned = (root/'migrations/001_ownership.sql').read_text().lower()
tables = set(re.findall(r'create table (?:if not exists )?(\w+)', schema))
print('M7 static preflight. No end-to-end acceptance implied.')
print('Schema:', ', '.join(sorted(tables)))
for area, gap, evidence in [
    ('Model', not ((root/'src/model.rs').is_file() and 'next_model' in db and 'model_answer' in db),
     'Missing explicit model queue or adapter.'),
    ('Memory', 'session_resources' not in tables,
     'Missing session resources. Verify persistent retrieval across clients and sessions.'),
    ('Job', not any('job' in t or 'schedul' in t for t in tables),
     'No scheduled job table. Verify timer firing and automatic callback after restart.'),
    ('Users', 'user_id' not in owned or 'owner_id' not in owned,
     'Missing ownership migration fields. Verify authenticated ownership and negative access tests.'),
]:
    print(area, 'GAP' if gap else 'REVIEW', evidence if gap else 'Inspect changed implementation and run integration tests.')
