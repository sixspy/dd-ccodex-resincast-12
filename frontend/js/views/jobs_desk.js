const JobsDesk = {
  props: ['items', 'pails'],
  emits: ['report-wrong', 'rebind', 'promote'],
  methods: {
    recon(j) { return j.reconciliation || null; },
    statusClass(j) {
      const r = this.recon(j);
      if (!r) return 'rc-badge-neutral';
      if (r.shadow) return 'rc-badge-shadow';
      if (r.official_deducted) return 'rc-badge-ok';
      if (r.binding_mismatch) return 'rc-badge-danger';
      return 'rc-badge-neutral';
    },
    correctPail(j) {
      return (this.pails || []).find((p) => p.recipe_code === j.recipe_code) || null;
    },
    reportWrong(j) {
      this.$emit('report-wrong', {
        job_id: j.id,
        amount_g: j.pour_weight_g || 0,
        evidence: '工单页对账发现桶贴与配方卡不一致（浇口双色交界/流痕异常）',
      });
    },
    rebind(j) {
      const p = this.correctPail(j);
      if (!p) { window.alert('找不到与工单配方 ' + j.recipe_code + ' 一致的料桶'); return; }
      this.$emit('rebind', { job_id: j.id, pail_id: p.id, pail_code: p.pail_code });
    },
    promote(j) {
      const r = this.recon(j);
      if (r && r.shadow) this.$emit('promote', r.shadow.id);
    },
  },
  template: `
    <div class="rc-card">
      <h2>浇注工单 <span class="rc-sub">扣料对账：正式行与影子错源条严格分开</span></h2>
      <table class="rc-table">
        <thead><tr><th>工单号</th><th>模具</th><th>配方卡</th><th>状态</th><th>扣料对账</th><th>错源处置</th></tr></thead>
        <tbody>
          <tr v-for="j in items" :key="j.id"
              :class="['rc-row', (recon(j) && (recon(j).binding_mismatch || recon(j).wrong_source_active)) ? 'rc-row-danger' : '']">
            <td>
              <strong>{{ j.job_code }}</strong>
              <div v-if="j.note" class="rc-note" :title="j.note">{{ j.note.length > 42 ? j.note.slice(0, 42) + '…' : j.note }}</div>
            </td>
            <td>{{ j.mold_code }}</td>
            <td>{{ j.recipe_code }}</td>
            <td>{{ j.status }}</td>
            <td>
              <span v-if="recon(j)" :class="['rc-badge', statusClass(j)]">{{ recon(j).deduction_status }}</span>
              <div v-if="recon(j) && recon(j).official_deducted" class="rc-muted">
                正式扣料 {{ recon(j).official_kg }}kg（{{ recon(j).official_line_count }} 行）
              </div>
              <div v-if="recon(j) && recon(j).shadow" class="rc-muted">
                影子条 {{ recon(j).shadow.record_code }} · {{ recon(j).shadow.batch_lot }}
              </div>
            </td>
            <td class="rc-actions-cell">
              <button v-if="recon(j) && recon(j).binding_mismatch && !recon(j).shadow"
                      class="rc-btn-mini rc-btn-danger" @click="reportWrong(j)">登记影子错源</button>
              <template v-if="recon(j) && recon(j).shadow && recon(j).shadow.status === '影子错源'">
                <button class="rc-btn-mini" @click="rebind(j)">改绑正确桶</button>
                <button class="rc-btn-mini rc-btn-primary" @click="promote(j)">原子升正</button>
              </template>
              <span v-if="recon(j) && recon(j).shadow && recon(j).shadow.status !== '影子错源'"
                    class="rc-muted">影子条：{{ recon(j).shadow.status }}</span>
              <span v-if="recon(j) && !recon(j).binding_mismatch && !recon(j).shadow && !recon(j).official_deducted"
                    class="rc-muted">正常待扣</span>
            </td>
          </tr>
        </tbody>
      </table>
      <p class="rc-hint">
        对账口径：影子错源条永远显示「影子错源·未升正」，不会被标成「扣料已完成」；
        只有桶与配方改对后原子升正，才生成正式扣料行。错绑工单不计入指标台在浇注、不计入合格产量。
      </p>
    </div>`,
};
