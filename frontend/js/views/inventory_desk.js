const InventoryDesk = {
  props: ['items'],
  template: `
    <div class="rc-card">
      <h2>树脂料桶 <span class="rc-sub">桶贴批次 · 配方绑定 · 龙头联锁</span></h2>
      <table class="rc-table">
        <thead><tr><th>桶号</th><th>桶贴配方</th><th>批次</th><th>余量(kg)</th><th>龙头/联锁</th><th>错绑工单</th></tr></thead>
        <tbody>
          <tr v-for="p in items" :key="p.id"
              :class="['rc-row', p.binding_ok === false ? 'rc-row-danger' : '']">
            <td><strong>{{ p.pail_code }}</strong><div class="rc-muted">{{ p.location }}</div></td>
            <td>{{ p.recipe_code }} · {{ p.resin_type }}</td>
            <td class="rc-lot">{{ p.batch_lot }}</td>
            <td :class="{ 'rc-num-danger': p.binding_ok === false }">{{ p.remain_kg }}</td>
            <td>
              <span :class="['rc-badge', p.binding_ok === false ? 'rc-badge-danger' : 'rc-badge-ok']">
                {{ p.valve }}
              </span>
            </td>
            <td>
              <span v-if="p.binding_ok === false" class="rc-badge rc-badge-danger">
                {{ p.mismatch_job_codes || ('#' + p.mismatch_job_count) }}
              </span>
              <span v-else class="rc-muted">绑定一致</span>
            </td>
          </tr>
        </tbody>
      </table>
      <p class="rc-hint">
        口径：桶贴写什么配方就只能跟什么配方的工单；PAIL-A01（L2025-1101，聚氨酯 PU-320）
        若被绑到环氧 EP-110 工单，龙头保持关闭，错绑扣料整笔取消，余量与桶贴批次一致、不得少截。
      </p>
    </div>`,
};
