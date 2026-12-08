const HandbookPanel = {
  props: ['sections'],
  template: `
    <div>
      <div class="rc-card" v-for="s in sections" :key="s.id"
           :class="['rc-handbook-card', s.kind === 'mnemonic' ? 'rc-mnemonic-card' : '']">
        <h3>
          <span v-if="s.kind === 'mnemonic'" class="rc-badge rc-badge-ok rc-mnemonic-badge">领料口诀</span>
          {{ s.title }}
        </h3>
        <p>{{ s.body }}</p>
      </div>
    </div>
  `,
};
