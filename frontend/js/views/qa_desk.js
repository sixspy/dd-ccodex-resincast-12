const QaDesk = {
  props: ['items'],
  template: `
    <div class="rc-card"><h2>硬度样 <span class="rc-sub">错源件读数不得回写为合格样</span></h2>
      <table class="rc-table"><thead><tr><th>样号</th><th>工单</th><th>硬度 HB</th><th>结果</th><th>来源校验</th></tr></thead>
      <tbody>
        <tr v-for="s in items" :key="s.id"
            :class="['rc-row', (s.wrong_source_active || s.binding_mismatch) ? 'rc-row-danger' : '']">
          <td>{{ s.sample_code }}</td>
          <td>{{ s.job_code }}<div class="rc-muted">{{ s.job_status }}</div></td>
          <td>{{ s.shored_hb == null ? '—' : s.shored_hb }}</td>
          <td>
            <span :class="['rc-badge', s.result === '合格' ? 'rc-badge-ok' : (s.result === '不合格' ? 'rc-badge-danger' : 'rc-badge-neutral')]">{{ s.result }}</span>
          </td>
          <td>
            <span v-if="s.wrong_source_active || s.binding_mismatch" class="rc-badge rc-badge-danger">
              错源件 · 禁判合格
            </span>
            <span v-else class="rc-badge rc-badge-ok">来源一致</span>
          </td>
        </tr>
      </tbody></table>
      <p class="rc-hint">若硬度数来自桶贴/配方不符的错源件，后端拒绝把该样回写为这张工单的合格样；
      错源工单须整模报废或影子隔离，不得盖脱模合格。</p>
    </div>`,
};
