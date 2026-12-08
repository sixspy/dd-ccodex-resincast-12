const MetricDashboard = {
  props: ['tiles', 'busyBays', 'lowPails', 'wrongCount', 'mismatchCount'],
  emits: ['open-pour', 'open-claim'],
  template: `
    <section>
      <div class="rc-tiles">
        <div class="rc-tile" v-for="(n, label) in tiles" :key="label">
          <h3>{{ label }}</h3>
          <div class="num">{{ n }}</div>
        </div>
      </div>
      <div v-if="wrongCount > 0 || mismatchCount > 0" class="rc-alert-danger">
        ⚠ 错源联锁：{{ mismatchCount }} 张工单桶贴与配方卡错绑、{{ wrongCount }} 条影子错源未升正。
        这些工单已从「在浇注」瓦片与合格产量中剔除；料桶页余量不得减少、龙头保持关闭。
      </div>
      <div class="rc-actions">
        <button class="rc-btn-primary" @click="$emit('open-pour')">开浇注</button>
        <button class="rc-btn-ghost" @click="$emit('open-claim')">占模具</button>
      </div>
      <div class="rc-card">
        <p>固化房占用：{{ busyBays }} 间 · 低余量料桶：{{ lowPails }} 桶</p>
        <p class="rc-muted">低余量变色与料桶页实账余量同口径：错绑错扣不会让 PAIL-A01 这类桶凭空掉余量。</p>
      </div>
    </section>
  `,
};
