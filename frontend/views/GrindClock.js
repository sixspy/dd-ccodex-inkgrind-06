(function (global) {
  const { defineComponent, ref, computed, onMounted, onBeforeUnmount, watch } = Vue;

  function formatClock(totalSeconds) {
    const s = Math.max(0, Math.floor(Number(totalSeconds) || 0));
    const h = Math.floor(s / 3600);
    const m = Math.floor((s % 3600) / 60);
    const sec = s % 60;
    const mm = String(m).padStart(2, "0");
    const ss = String(sec).padStart(2, "0");
    return h > 0 ? String(h).padStart(2, "0") + ":" + mm + ":" + ss : mm + ":" + ss;
  }

  // 研磨看板主秒表：只渲染正式钟权威读数。
  // 阀回讯中断 / 正式钟停止时，数字直接采用服务端冻结读数，本地节拍不 extrapolate。
  global.GrindClockWidget = defineComponent({
    name: "GrindClockWidget",
    props: {
      lotId: { type: [Number, String], required: true },
    },
    setup(props) {
      const snap = ref(null);
      const tick = ref(Date.now());
      const busy = ref(false);
      const message = ref("");
      const error = ref("");
      let pollTimer = null;
      let tickTimer = null;

      const running = computed(() => Boolean(snap.value && snap.value.board_stopwatch && snap.value.board_stopwatch.running));
      const valveOk = computed(() => Boolean(snap.value && snap.value.valve_ok));

      const displaySeconds = computed(() => {
        const s = snap.value;
        if (!s) return 0;
        if (running.value && s.official && s.official.started_at) {
          const anchor = Date.parse(s.official.started_at);
          const segment = Number.isFinite(anchor) ? Math.max(0, Math.floor((tick.value - anchor) / 1000)) : 0;
          return Number(s.official.banked_seconds || 0) + segment;
        }
        return Number(s.board_stopwatch ? s.board_stopwatch.elapsed_seconds : 0) || 0;
      });

      const statusText = computed(() => {
        if (!snap.value) return "读取钟面…";
        if (running.value) return "正式计时中";
        if (!valveOk.value) return "阀回讯中断 · 主秒表冻结";
        if (snap.value.official && snap.value.official.state === "stopped") return "正式钟已停";
        return "未开计时";
      });

      const draftHint = computed(() => {
        const d = snap.value && snap.value.draft;
        if (!d) return "";
        if (d.status === "active") {
          return "阀断期间已开影子草稿 #" + d.id + "（在分散釜页边缘草稿角单独计时，不计入本主秒表）";
        }
        if (d.status === "quarantined") {
          return "已把误走秒数剔除到草稿角 #" + d.id + "（" + d.elapsed_seconds + "s），正式钟停在断讯读数";
        }
        return "";
      });

      async function refresh() {
        try {
          snap.value = await InkApi.grindClock(props.lotId);
          error.value = "";
        } catch (e) {
          error.value = e.message || "钟面读取失败";
        }
      }

      async function start() {
        busy.value = true;
        message.value = "";
        error.value = "";
        try {
          const body = await InkApi.startGrindClock(props.lotId);
          snap.value = body;
          message.value = body.message || "计时已启动";
          tick.value = Date.now();
        } catch (e) {
          error.value = e.message || "开钟失败";
        } finally {
          busy.value = false;
        }
      }

      async function reconcile() {
        busy.value = true;
        message.value = "";
        error.value = "";
        try {
          const body = await InkApi.reconcileGrindClock(props.lotId);
          snap.value = body;
          const r = body.reconciled || {};
          message.value =
            "对账完成：正式钟停在 " + (r.frozen_official_seconds || 0) +
            "s，剔除误走 " + (r.quarantined_seconds || 0) + "s 到草稿角";
        } catch (e) {
          error.value = e.message || "对账失败";
        } finally {
          busy.value = false;
        }
      }

      watch(
        () => props.lotId,
        () => {
          snap.value = null;
          message.value = "";
          refresh();
        }
      );

      onMounted(() => {
        refresh();
        pollTimer = setInterval(refresh, 1000);
        tickTimer = setInterval(() => {
          tick.value = Date.now();
        }, 250);
      });
      onBeforeUnmount(() => {
        if (pollTimer) clearInterval(pollTimer);
        if (tickTimer) clearInterval(tickTimer);
      });

      return {
        snap, tick, busy, message, error, running, valveOk,
        displaySeconds, statusText, draftHint, formatClock, start, reconcile,
      };
    },
    template: `
      <div class="grind-clock-widget" :class="{ 'is-running': running, 'is-valve-broken': snap && !snap.valve_ok }">
        <div class="clock-head">
          <h4>研磨主秒表</h4>
          <span class="clock-status" :class="running ? 'ok' : (snap && !snap.valve_ok ? 'danger' : 'muted')">{{ statusText }}</span>
        </div>
        <div class="stopwatch-digits" :class="{ ticking: running }">{{ formatClock(displaySeconds) }}</div>
        <div class="valve-pointer-row">
          <span class="valve-pointer" :class="valveOk ? 'open' : 'closed'" aria-hidden="true">
            <span class="valve-needle"></span>
          </span>
          <span>阀位指针：<strong :class="valveOk ? 'lamp-ok-text' : 'lamp-danger-text'">{{ valveOk ? '开启 · 回讯正常' : '关闭 · 回讯中断' }}</strong></span>
        </div>
        <div class="lamp-row">
          <span class="lamp" :class="snap && snap.lamps && snap.lamps.solvent_valve_ok ? 'on-ok' : 'on-danger'">溶剂阀回讯</span>
          <span class="lamp" :class="snap && snap.lamps && snap.lamps.wash_complete ? 'on-ok' : 'on-warn'">清洗灯</span>
          <span class="lamp" :class="snap && snap.lamps && snap.lamps.viscosity_pass ? 'on-ok' : 'on-warn'">粘度灯</span>
        </div>
        <div class="clock-actions">
          <button class="btn primary" type="button" :disabled="busy" @click="start">启动研磨计时</button>
          <button class="btn" type="button" :disabled="busy" @click="reconcile">对账剔除误走秒</button>
        </div>
        <p v-if="message" class="clock-note ok-text">{{ message }}</p>
        <p v-if="draftHint" class="clock-note draft-hint">{{ draftHint }}</p>
        <p v-if="error" class="error-banner">{{ error }}</p>
      </div>
    `,
  });
})(window);
