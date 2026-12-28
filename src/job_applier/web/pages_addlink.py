"""The "Add jobs by link" panel (opened from Discover and from the Applications board). Markup only: addlink.js does the
work through POST /api/links/add and GET /api/links/status. A bottom sheet on a phone, a centred panel on a desktop."""

from __future__ import annotations

BUTTON = '<button type="button" class="ghost js-addlink" aria-haspopup="dialog">Add jobs by link</button>'

PANEL = (
    '<div class="sheet alsheet" id="alsheet" hidden role="dialog" aria-modal="true" aria-labelledby="al-h"><div class="panel alpanel">'
    '<h2 id="al-h">Add jobs by link</h2>'
    '<p class="mut small">For jobs the daily check missed. Each link is read, then added to Picked. '
    'Nothing is sent: you still check each form and type submit.</p>'
    '<div id="al-form">'
    '<label for="al-text">Links, one per line (up to 100)</label>'
    '<textarea id="al-text" rows="6" spellcheck="false" autocapitalize="off" autocorrect="off" placeholder="https://"></textarea>'
    '<label for="al-file">Or a CSV file (up to 1 MB and 500 rows)</label>'
    '<input type="file" id="al-file" accept=".csv,text/csv">'
    '<p class="mut small" id="al-fileinfo"></p>'
    '<p class="mut small">The CSV needs a header row with a url or link column. Optional columns: company, title (or role), notes, location.</p>'
    '<p class="btnrow"><button type="button" class="ghost js-close">Cancel</button> '
    '<button type="button" class="primary" id="al-go" data-busy="Adding...">Add links</button></p></div>'
    '<div id="al-prog" hidden><p id="al-line" role="status" aria-live="polite"><b></b></p>'
    '<div class="albar" aria-hidden="true"><i id="al-fill"></i></div></div>'
    '<ul id="al-results" class="alresults"></ul>'
    '<p id="al-msg" role="status" class="mut small"></p>'
    '<p class="btnrow" id="al-after" hidden><button type="button" class="ghost" id="al-more">Add more</button> '
    '<button type="button" class="primary js-close">Done</button></p>'
    '</div></div>')
