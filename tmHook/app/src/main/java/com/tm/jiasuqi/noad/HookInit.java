package com.tm.jiasuqi.noad;

import android.app.Activity;
import android.os.Bundle;

import java.lang.reflect.Constructor;

import de.robv.android.xposed.IXposedHookLoadPackage;
import de.robv.android.xposed.IXposedHookZygoteInit;
import de.robv.android.xposed.XC_MethodHook;
import de.robv.android.xposed.XposedBridge;
import de.robv.android.xposed.XposedHelpers;
import de.robv.android.xposed.callbacks.XC_LoadPackage;

public class HookInit implements IXposedHookLoadPackage, IXposedHookZygoteInit {

    private static final String PKG = "com.tm.jiasuqi.gameboost";
    private static volatile boolean injected;
    private static volatile boolean shouldSkipAd;
    private static volatile String transId;

    @Override public void initZygote(StartupParam p) {}

    @Override
    public void handleLoadPackage(XC_LoadPackage.LoadPackageParam lpp) throws Throwable {
        if (!PKG.equals(lpp.packageName)) return;
        ClassLoader cl = lpp.classLoader;

        // ====== 1. ADActivity → 关闭广告 ======
        try {
            Class<?> adAct = XposedHelpers.findClass("com.qq.e.ads.ADActivity", cl);
            XposedBridge.hookMethod(adAct.getDeclaredMethod("onCreate", Bundle.class),
                new XC_MethodHook() {
                    protected void afterHookedMethod(MethodHookParam p) {
                        Activity a = (Activity) p.thisObject;
                        new Thread(() -> {
                            try { Thread.sleep(shouldSkipAd ? 500L : 1500L); }
                            catch (InterruptedException ex) { return; }
                            a.runOnUiThread(() -> a.finish());
                            shouldSkipAd = false;
                            injected = false;
                            transId = null;
                        }).start();
                    }
                });
        } catch (Throwable e) {}

        // ====== 2. ADListenerAdapter → 注入奖励 type=104 ======
        hookGdt(cl, "com.qq.e.ads.interstitial2.ADListenerAdapter");
        hookGdt(cl, "com.qq.e.ads.rewardvideo.RewardVideoAD$ADListenerAdapter");

        // ====== 3. 绕过30s冷却 ======
        try {
            Class<?> ef = XposedHelpers.findClass("e6.f", cl);
            XposedHelpers.findAndHookMethod(ef, "h", new XC_MethodHook() {
					protected void afterHookedMethod(MethodHookParam p) {
						try {
							XposedHelpers.callMethod(p.getResult(), "setValue", "立即观看");
						} catch (Throwable e) {}
					}
				});
            XposedHelpers.findAndHookMethod(ef, "d", new XC_MethodHook() {
					protected void beforeHookedMethod(MethodHookParam p) {
						p.setResult(true);
					}
				});
            XposedBridge.log("[TM] cooldown bypass OK");
        } catch (Throwable e) {}
		
		
		// ====== Sigmob Portrait/Landscape → 注入 complete 事件 + 关闭 ======
		try {
			Class<?> adAct = XposedHelpers.findClass(
				"com.sigmob.sdk.base.common.AdActivity", cl);
			XposedBridge.hookMethod(
				adAct.getDeclaredMethod("onCreate", Bundle.class),
				new XC_MethodHook() {
					protected void afterHookedMethod(MethodHookParam p) {
						Activity a = (Activity) p.thisObject;
						String name = a.getClass().getSimpleName();
						if (!name.contains("Portrait") && !name.contains("Landscape")) return;

						new Thread(() -> {
							try {
								// 等 delegate 初始化
								Thread.sleep(600);
								// 获取 delegate j
								Object delegate = XposedHelpers.getObjectField(a, "l");
								if (delegate != null) {
									// ★ 发送 complete → 触发奖励
									XposedHelpers.callMethod(delegate, "a",
															 "action.rewardedvideo.complete");
									XposedBridge.log("[TM] Sigmob " + name + " reward sent");
								}
								Thread.sleep(300);
								// 调用 b() 关闭
								XposedHelpers.callMethod(a, "b");
								XposedBridge.log("[TM] Sigmob " + name + " closed");
							} catch (Throwable e) {
								a.runOnUiThread(() -> a.finish());
							}
						}).start();
					}
				});
			XposedBridge.log("[TM] Sigmob OK");
		} catch (Throwable e) {
			XposedBridge.log("[TM] Sigmob FAIL: " + e.getMessage());
		}
    }

    private void hookGdt(ClassLoader cl, String className) {
        try {
            final Class<?> evtCls = XposedHelpers.findClass(
                "com.qq.e.comm.adevent.ADEvent", cl);
            Class<?> adapter = XposedHelpers.findClass(className, cl);

            XposedHelpers.findAndHookMethod(adapter, "onADEvent", evtCls,
                new XC_MethodHook() {
                    protected void beforeHookedMethod(MethodHookParam p) {
                        try {
                            Object e = p.args[0];
                            if (e == null) return;
                            int t = (Integer) XposedHelpers.callMethod(e, "getType");

                            if (t == 105) shouldSkipAd = true;

                            if (t == 100) {
                                try { transId = (String) XposedHelpers.callMethod(
										e, "getParam", String.class); }
                                catch (Throwable ex) {}
                            }

                            if (t == 100 && !injected) {
                                injected = true;
                                final String tid = transId;
                                new Thread(() -> {
                                    try {
                                        Thread.sleep(200);
                                        Constructor<?> ctor = evtCls.getDeclaredConstructor(
                                            int.class, Object[].class);
                                        ctor.setAccessible(true);
                                        XposedHelpers.callMethod(p.thisObject, "onADEvent",
																 ctor.newInstance(104,
																				  new Object[]{tid != null ? tid : "", 1}));
                                    } catch (Throwable ex) {}
                                }).start();
                            }
                        } catch (Throwable ignored) {}
                    }
                });
        } catch (Throwable e) {}
    }
}
