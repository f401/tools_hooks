package io.github.ddzhook;

import android.app.Activity;
import android.content.pm.PackageInfo;
import android.os.Bundle;

import java.lang.reflect.Constructor;
import java.lang.reflect.Field;
import java.lang.reflect.Method;

import de.robv.android.xposed.IXposedHookLoadPackage;
import de.robv.android.xposed.IXposedHookZygoteInit;
import de.robv.android.xposed.XC_MethodHook;
import de.robv.android.xposed.XposedHelpers;
import de.robv.android.xposed.callbacks.XC_LoadPackage;

/**
 * 「地主不看广告」— v8.055.016
 *
 * 修复: shouldSkipAd 只控制关闭速度, 不控制是否注入假事件
 *       移除 ADActivity 3秒兜底, 避免过早关闭打断奖励
 */
public class HookInit implements IXposedHookLoadPackage, IXposedHookZygoteInit {

    private static final String PKG = "com.qqgame.hlddz";
    private static volatile boolean shouldSkipAd = false;
    private static volatile boolean inited = false;

    @Override
    public void initZygote(StartupParam p) {}

    @Override
    public void handleLoadPackage(XC_LoadPackage.LoadPackageParam lpp) throws Throwable {
        if (inited || !PKG.equals(lpp.packageName)) return;
        inited = true;
        ClassLoader cl = lpp.classLoader;

        // ADActivity.onCreate: 读字段 "a"
        try {
            Class<?> c = XposedHelpers.findClass("com.qq.e.tg.ADActivity", cl);
            XposedHelpers.findAndHookMethod(c, "onCreate", Bundle.class,
                new XC_MethodHook() {
                    protected void afterHookedMethod(MethodHookParam p) {
                        try {
                            Field f = p.thisObject.getClass().getDeclaredField("a");
                            f.setAccessible(true);
                            f.get(p.thisObject);
                        } catch (Throwable ignored) {}
                    }
                });
        } catch (Throwable e) {}

        // MainActivity.onCreate → 版本检查
        try {
            Class<?> c = XposedHelpers.findClass(PKG + ".MainActivity", cl);
            XposedHelpers.findAndHookMethod(c, "onCreate", Bundle.class,
                new XC_MethodHook() {
                    protected void afterHookedMethod(MethodHookParam p) {
                        new Thread("ver-check") { public void run() {
								try { Thread.sleep(20000); }
								catch (InterruptedException e) { return; }
								try {
									Activity a = (Activity) p.thisObject;
									a.getPackageManager().getPackageInfo(
										lpp.packageName, 0);
								} catch (Throwable ignored) {}
							}}.start();
                    }
                });
        } catch (Throwable e) {}

        // delegate 类: onResume → 关闭, onDestroy → 重置
        hookDelegate(cl, "com.qq.e.comm.plugin.tangramrewardvideo.b", "p", true,  null);
        hookDelegate(cl, "com.qq.e.comm.plugin.tangramrewardvideo.c", "b", false, null);
        hookDelegate(cl, "com.qq.e.comm.plugin.tangramrewardvideo.f", "b", false, null);
        hookDelegate(cl, "com.qq.e.comm.plugin.tangramrewardvideo.a", "n", false, "s");
        hookDelegate(cl, "com.qq.e.comm.plugin.base.ad.c.b.d",           "a", true,  null);
        hookDelegate(cl, "com.qq.e.comm.plugin.base.ad.c.a.a",           "b", true,  null);

        // ADListenerAdapter.onADEvent: ★始终注入假事件★
        hookADEvent(cl);
    }

    // ================================================================
    // delegate: onResume → 关闭, onDestroy → 重置
    // ================================================================
    private void hookDelegate(ClassLoader cl, String name,
							  final String target,
							  final boolean isField,
							  final String extra) {
        try {
            Class<?> c = XposedHelpers.findClass(name, cl);

            XposedHelpers.findAndHookMethod(c, "onResume", new XC_MethodHook() {
					protected void afterHookedMethod(MethodHookParam p) {
						if (extra != null) {
							try {
								Field f = findField(p.thisObject.getClass(), extra);
								f.setAccessible(true);
								f.set(p.thisObject, 1);
							} catch (Throwable ignored) {}
						}
						final long delay = shouldSkipAd ? 500L : 1500L;
						new Thread("ad-close") { public void run() {
								try { Thread.sleep(delay); }
								catch (InterruptedException e) { return; }
								try {
									if (isField) {
										Field f = findField(
											p.thisObject.getClass(), target);
										f.setAccessible(true);
										final Object a = f.get(p.thisObject);
										if (a instanceof Activity) {
											((Activity) a).runOnUiThread(new Runnable() {
													public void run() {
														((Activity) a).finish(); }
												});
										}
									} else {
										Method m = p.thisObject.getClass()
											.getDeclaredMethod(target);
										m.setAccessible(true);
										m.invoke(p.thisObject);
									}
								} catch (Throwable ignored) {}
							}}.start();
					}
				});

            // ★ onDestroy: 重置, 准备下一个广告
            XposedHelpers.findAndHookMethod(c, "onDestroy", new XC_MethodHook() {
					protected void afterHookedMethod(MethodHookParam p) {
						shouldSkipAd = false;
					}
				});

        } catch (Throwable e) {}
    }

    // ================================================================
    // ADListenerAdapter.onADEvent
    //
    // ★ 修复: type=4 总是注入假事件, 不受 shouldSkipAd 影响
    //   shouldSkipAd 只控制 delegate 关闭延迟, 不控制奖励注入
    // ================================================================
    private void hookADEvent(ClassLoader cl) {
        try {
            final Class<?> evtCls = XposedHelpers.findClass(
                "com.qq.e.comm.adevent.ADEvent", cl);
            Class<?> adp = XposedHelpers.findClass(
                "com.qq.e.tg.rewardAD.TangramRewardAD$ADListenerAdapter", cl);

            XposedHelpers.findAndHookMethod(adp, "onADEvent", evtCls,
				new XC_MethodHook() {
					protected void beforeHookedMethod(MethodHookParam p) {
						try {
							Object e = p.args[0];
							if (e == null) return;
							int t = (Integer) XposedHelpers.callMethod(e, "getType");

							// type=5: 标记快速关闭
							if (t == 5) {
								shouldSkipAd = true;
							}

							// type=4: ★始终拦截 + 注入假事件★
							if (t == 4) {
								p.setResult(null);
								new Thread("ad-fake") { public void run() {
										try { Thread.sleep(100); }
										catch (InterruptedException e) { return; }
										try {
											Constructor<?> ctor =
												evtCls.getDeclaredConstructor(
												int.class, Object[].class);
											ctor.setAccessible(true);
											XposedHelpers.callMethod(p.thisObject,
																	 "onADEvent",
																	 ctor.newInstance(16,
																					  new Object[]{Boolean.FALSE, -1}));
											XposedHelpers.callMethod(p.thisObject,
																	 "onADEvent",
																	 ctor.newInstance(5, new Object[0]));
											XposedHelpers.callMethod(p.thisObject,
																	 "onADEvent",
																	 ctor.newInstance(8, new Object[0]));
										} catch (Throwable ignored) {}
									}}.start();
							}
						} catch (Throwable ignored) {}
					}
				});
        } catch (Throwable e) {}
    }

    // ================================================================
    // 工具
    // ================================================================
    private Field findField(Class<?> c, String name) throws NoSuchFieldException {
        for (Class<?> cur = c; cur != null && cur != Object.class;
		cur = cur.getSuperclass()) {
            try { return cur.getDeclaredField(name); }
            catch (NoSuchFieldException e) {}
        }
        throw new NoSuchFieldException(name);
    }
}
