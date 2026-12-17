{
    'name': 'Cloud Documents Lite',
    'version': '15.0.1.0.0',
    'category': 'Productivity/Documents',
    'summary': 'Store the attachments of your records in your own Google Drive: one folder per record, '
               'a queue with retries and a log. Lite: Google Drive, 1 account, 1 rule, 200 files in total.',
    'description': """
Cloud Documents Lite
====================
Send the attachments of your Odoo records to your own Google Drive, automatically.

* A folder rule picks a model (for example Sales Orders), an optional filter and a folder
  template such as "{model_label}/{record_name} ({id})". Every attachment of a matching record
  is uploaded into the record's folder; changed files are updated, renamed files renamed.
* Your own Google Cloud app registration (OAuth 2.0 with PKCE). The credentials stay on your
  server: never shown again, never sent to the browser, never written to the log.
* Uploads run in a queue, every few minutes, never inside a user's request: retries with
  back-off (Retry-After honoured), large files sent in chunks, every upload verified (size and
  MD5 checksum), idempotent retries (no duplicates).
* When a file changed both in Odoo and in the cloud, both versions are kept.
* Record renamed: its folder is renamed too.
* "Cloud folder" in the form view menu of the record: the folder link and the synced files,
  shown with each user's own access rights.
* Dashboard: accounts, files synced, queue, conflicts, recent failures with Retry, storage used.
* Append-only log of every upload. English and Arabic.

Lite edition limits (fully disclosed)
-------------------------------------
* Google Drive only (My Drive and shared drives).
* 1 cloud account and 1 folder rule (so one model of your choice).
* Odoo to cloud only, keeping a copy in Odoo.
* Up to 200 files synced in total (a cumulative counter that never decreases). Further files
  wait in the queue as "Needs Pro".
* One company.
* Files already synced stay available, settings stay editable and the account can always be
  removed.

A Pro edition is available.
""",
    'author': 'Elaf Development',
    'website': 'https://www.elaf-development.com/',
    'support': 'info@elaf-development.com',
    'license': 'LGPL-3',
    'depends': ['base', 'web', 'mail'],
    'external_dependencies': {'python': ['requests']},
    'data': [
        'security/cloud_security.xml',
        'security/ir.model.access.csv',
        'data/cloud_data.xml',
        'data/cloud_usage_data.xml',
        'views/cloud_account_views.xml',
        'views/cloud_rule_views.xml',
        'views/cloud_sync_views.xml',
        'views/res_config_settings_views.xml',
        'views/cloud_menus.xml',
    ],
    'assets': {
        'web.assets_backend': [
            'elaf_cloud_docs_lite/static/src/scss/elaf_tokens.scss',
            'elaf_cloud_docs_lite/static/src/dashboard/*.js',
            'elaf_cloud_docs_lite/static/src/comparison/*.js',
            'elaf_cloud_docs_lite/static/src/panel/*.js',
        ],
        # Odoo 15: OWL templates are loaded from web.assets_qweb (16+: web.assets_backend)
        'web.assets_qweb': [
            'elaf_cloud_docs_lite/static/src/dashboard/*.xml',
            'elaf_cloud_docs_lite/static/src/comparison/*.xml',
            'elaf_cloud_docs_lite/static/src/panel/*.xml',
        ],
    },
    'images': ['static/description/banner.png', 'static/description/main_screenshot.png'],
    'post_init_hook': 'post_init_hook',
    'uninstall_hook': 'uninstall_hook',
    'application': True,
    'installable': True,
}
