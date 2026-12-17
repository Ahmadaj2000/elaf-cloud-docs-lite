from odoo import api, fields, models

from .cloud_job import BATCH_PARAM, DEFAULT_BATCH

INTERVAL_MIN, INTERVAL_MAX = 1, 1440


class ResConfigSettings(models.TransientModel):
    _inherit = 'res.config.settings'

    elaf_cloud_interval = fields.Integer(
        string='Run the sync queue every (minutes)', compute='_compute_elaf_cloud_interval',
        inverse='_inverse_elaf_cloud_interval', readonly=False)
    elaf_cloud_batch = fields.Integer(string='Jobs per account and run', default=DEFAULT_BATCH,
                                      config_parameter=BATCH_PARAM)
    elaf_cloud_redirect_uri = fields.Char(string='OAuth redirect URI', compute='_compute_elaf_cloud_redirect_uri')

    def _elaf_cron(self):
        return self.env.ref('elaf_cloud_docs_lite.cron_cloud_queue', raise_if_not_found=False)

    @api.depends('company_id')
    def _compute_elaf_cloud_interval(self):
        cron = self._elaf_cron()
        for settings in self:
            # sudo: reads the schedule of the module's own cron.
            settings.elaf_cloud_interval = cron.sudo().interval_number if cron else 5

    def _inverse_elaf_cloud_interval(self):
        if not self.env.user.has_group('base.group_system'):
            return
        cron = self._elaf_cron()
        for settings in self:
            if cron:
                minutes = max(INTERVAL_MIN, min(INTERVAL_MAX, settings.elaf_cloud_interval or 5))
                cron.sudo().write({'interval_number': minutes, 'interval_type': 'minutes'})

    @api.depends('company_id')
    def _compute_elaf_cloud_redirect_uri(self):
        uri = self.env['elaf.cloud.account']._elaf_redirect_uri()
        for settings in self:
            settings.elaf_cloud_redirect_uri = uri

    def set_values(self):
        if self.elaf_cloud_batch:
            self.elaf_cloud_batch = max(1, min(500, self.elaf_cloud_batch))
        return super().set_values()
