import { useEffect, useState } from "react";

// 页面倒计时仅作提示：真正的截止裁决在服务端按整数秒模拟时钟进行。
// 以服务端返回的 seconds_to_deadline 为基准，本地每秒递减，每次轮询重新对齐。
export default function Countdown({
  seconds,
  syncKey,
  status,
}: {
  seconds: number;
  syncKey: string; // 每次服务端轮询变化，用于重新对齐
  status: string;
}) {
  const [value, setValue] = useState(seconds);

  useEffect(() => setValue(seconds), [seconds, syncKey]);

  useEffect(() => {
    if (status !== "OPEN") return;
    const timer = setInterval(() => setValue((v) => (v > 0 ? v - 1 : 0)), 1000);
    return () => clearInterval(timer);
  }, [status, syncKey]);

  if (status !== "OPEN") return <span className="muted">已结束</span>;
  return (
    <span className={value <= 5 ? "countdown countdown-hot" : "countdown"} title="页面倒计时仅提示，以服务端整数秒裁决为准">
      距截止 {value}s
    </span>
  );
}
