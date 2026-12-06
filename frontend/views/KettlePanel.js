(function (global) {
  const { defineComponent, ref, onMounted, onBeforeUnmount } = Vue;

  function formatClock(totalSeconds) {
    const s = Math.max(0, Math.floor(Number(totalSeconds) || 0));
    const m = Math.floor(s / 60);
    const sec = s % 60;
    return String(m).padStart(2, "0") + ":" + String(sec).padStart(2, "0");
  }

  global.KettlePanel = defineComponent({
    template: `
      <div class="panel-page kettle-page">
        <h2 style="margin-top:0">分散釜与投料</h2>
        <p class="lot-meta">未对中禁止记湿重；双路投料须分通道登记；<strong>溶剂阀回讯断禁开研磨计时</strong>。
          溶剂阀回讯、清洗灯、粘度灯是三盏独立的灯，任一盏亮都不能代替阀回讯。</p>
        <div class="kettle-layout">
          <div class="kettle-main">
            <div class="panel-grid">
              <div class="panel-card" v-for="k in kettles" :key="k.kettle_no">
                <h3>{{ k.label }}（{{ k.kettle_no }}）</h3>
                <div class="tag-row">
                  <span class="valve-pointer-mini" :class="k.solvent_valve_ok ? 'open' : 'closed'">
                    <span class="valve-needle"></span>
                    阀位指针 {{ k.solvent_valve_ok ? '开' : '关' }}
                  </span>
                  <span class="tag" :class="k.solvent_valve_ok ? 'ok' : 'warn'">溶剂阀回讯 {{ k.solvent_valve_ok ? '正常' : '中断' }}</span>
                  <span class="tag" :class="k.wash_complete ? 'ok' : 'warn'">清洗灯 {{ k.wash_complete ? '亮' : '灭' }}</span>
                  <span class="tag muted-tag">粘度灯见粘度台</span>
                </div>
                <p class="lot-meta">占用批次 {{ k.occupied_lot_id || '空闲' }} · 对中 {{ k.aligned ? '是' : '否' }}</p>
                <div class="field">
                  <label>批次 ID（甲路径计时/投料目标）</label>
                  <input v-model.number="feed.lot_id" type="number" />
                </div>
                <div class="field">
                  <label>通道</label>
                  <select v-model="feed.channel">
                    <option value="A">A 路</option>
                    <option value="B">B 路</option>
                  </select>
                </div>
                <div class="field">
                  <label>湿重 g</label>
                  <input v-model.number="feed.wet_weight_g" type="number" step="0.1" />
                </div>
                <div class="field">
                  <label>溶剂减重 g</label>
                  <input v-model.number="feed.solvent_reduction_g" type="number" step="0.1" />
                </div>
                <div class="kettle-actions">
                  <button class="btn primary" @click="submitFeed(k.kettle_no)">登记投料</button>
                  <button class="btn" @click="completeWash(k.kettle_no)">标记清洗完成</button>
                </div>
                <div class="kettle-clock-actions">
                  <button class="btn" :class="k.solvent_valve_ok ? 'danger' : 'primary'" @click="toggleValve(k)">
                    {{ k.solvent_valve_ok ? '模拟阀回讯中断' : '恢复阀回讯' }}
                  </button>
                  <button class="btn primary" @click="startJiaTimer(k)">开正式计时（甲·同事务闸）</button>
                </div>
              </div>
            </div>
            <p v-if="message" class="error-banner" style="margin-top:1rem">{{ message }}</p>
            <p v-if="actionMsg" class="action-banner" :class="actionOk ? 'ok-banner' : 'error-banner'">{{ actionMsg }}</p>
          </div>

          <!-- 影子计时草稿角：固定在分散釜页边缘，不占用研磨看板主秒表 -->
          <aside class="draft-corner" aria-label="影子计时草稿角">
            <div class="draft-corner-head">
              <h3>影子计时草稿角</h3>
              <span class="tag trial">非正式工时</span>
            </div>
            <p class="lot-meta">阀回讯中断时，看板开钟只在这里落影子草稿；回讯恢复后原子升正为从零起的正式钟，草稿秒数不并入正式钟。误走秒数也只剔除到这里。</p>
            <p v-if="!drafts.length" class="empty-hint">暂无影子草稿</p>
            <div v-for="d in drafts" :key="d.id" class="draft-item" :class="'draft-state-' + d.status">
              <div class="draft-item-row">
                <strong>#{{ d.id }} {{ d.lot_code || ('批次 ' + d.lot_id) }}</strong>
                <span class="tag" :class="draftTagClass(d)">{{ draftLabel(d) }}</span>
              </div>
              <div class="lot-meta">釜 {{ d.kettle_no }}{{ d.hue_name ? ' · ' + d.hue_name : '' }}</div>
              <div class="draft-clock">{{ formatClock(d.elapsed_seconds) }}</div>
              <p v-if="d.note" class="lot-meta draft-note">{{ d.note }}</p>
            </div>
          </aside>
        </div>
      </div>
    `,
    setup() {
      const kettles = ref([]);
      const drafts = ref([]);
      const message = ref("");
      const actionMsg = ref("");
      const actionOk = ref(false);
      const feed = ref({
        lot_id: 1,
        channel: "A",
        wet_weight_g: 120,
        solvent_reduction_g: 8,
        same_pen_aligned: true,
      });
      let draftTimer = null;

      async function load() {
        const data = await InkApi.kettles();
        kettles.value = data.kettles || [];
      }

      async function loadDrafts() {
        const all = [];
        for (const k of kettles.value.length ? kettles.value : [{ kettle_no: 1 }]) {
          try {
            const data = await InkApi.kettleDrafts(k.kettle_no);
            all.push(...(data.drafts || []));
          } catch (e) {
            /* 单釜草稿读取失败不影响其它釜 */
          }
        }
        all.sort((a, b) => b.id - a.id);
        drafts.value = all;
      }

      async function refreshAll() {
        await load();
        await loadDrafts();
      }

      function flash(text, ok) {
        actionMsg.value = text;
        actionOk.value = !!ok;
      }

      async function submitFeed(kettleNo) {
        message.value = "";
        try {
          await InkApi.feed(kettleNo, feed.value);
          message.value = "釜 " + kettleNo + " 投料已登记";
          await load();
        } catch (e) {
          message.value = e.message;
        }
      }

      async function completeWash(kettleNo) {
        try {
          await InkApi.washComplete(kettleNo);
          message.value = "釜 " + kettleNo + " 清洗完成（清洗灯亮不代表阀回讯正常）";
          await load();
        } catch (e) {
          message.value = e.message;
        }
      }

      async function toggleValve(k) {
        try {
          const res = await InkApi.setValve(k.kettle_no, !k.solvent_valve_ok);
          const t = res.clock_transition || {};
          if (!k.solvent_valve_ok) {
            flash(
              "釜 " + k.kettle_no + " 阀回讯已恢复；升正草稿 " + (t.promoted_drafts || []).length +
              " 张，正式钟从零另起",
              true
            );
          } else {
            flash("釜 " + k.kettle_no + " 阀回讯已打成中断：正式计时禁开/冻结，看板主秒表停止", false);
          }
          await refreshAll();
        } catch (e) {
          flash(e.message, false);
        }
      }

      async function startJiaTimer(k) {
        try {
          const res = await InkApi.startGrindTimer(k.kettle_no, feed.value.lot_id);
          flash("甲路径：釜 " + k.kettle_no + " 批次 " + feed.value.lot_id + " 正式计时已在同事务开启", true);
          await refreshAll();
        } catch (e) {
          flash("甲路径拒绝开计时：" + e.message, false);
        }
      }

      function draftLabel(d) {
        if (d.status === "promoted") return "已升正为正式钟";
        if (d.kind === "quarantine") return "误走秒已剔除";
        if (d.status === "active") return "影子草稿·计时中";
        return d.status;
      }

      function draftTagClass(d) {
        if (d.status === "promoted") return "ok";
        if (d.kind === "quarantine") return "warn";
        return "trial";
      }

      onMounted(async () => {
        await refreshAll();
        draftTimer = setInterval(loadDrafts, 1000);
      });
      onBeforeUnmount(() => {
        if (draftTimer) clearInterval(draftTimer);
      });

      return {
        kettles, drafts, feed, message, actionMsg, actionOk,
        submitFeed, completeWash, toggleValve, startJiaTimer,
        formatClock, draftLabel, draftTagClass,
      };
    },
  });
})(window);
