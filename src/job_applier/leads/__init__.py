"""Lead importer: reads public lead lists the owner names in the private settings and SUGGESTS companies.

It never adds a company: it writes only the lead_suggestions table. The one network step is ``fetch_leads``.
"""
