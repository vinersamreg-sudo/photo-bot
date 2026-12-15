package ru.ravuna.studio;

public class EditsTest {
    static void check(boolean ok) {
        if (!ok) throw new AssertionError();
    }
    public static void main(String[] args) {
        int[] natural = Edits.preset(0);
        float[] m = Edits.matrix(natural);
        for (int i=0; i<20; i++) check(m[i] == (i%6==0 ? 1f : 0f));
        natural[0] = 100;
        check(Edits.preset(0)[0] == 0);
        float[] bw = Edits.matrix(Edits.preset(4));
        for (int i=0; i<5; i++) check(bw[i]==bw[i+5] && bw[i]==bw[i+10]);
        for(int p=0; p<Edits.NAMES.length; p++) {
            float[] a = Edits.matrix(Edits.preset(p));
            for(float f:a) check(Float.isFinite(f));
            check(a[18]==1 && a[19]==0);
        }
        check(Edits.size(6000,6000)==3072 && Edits.size(4000,6000)==2048);
        check(Edits.size(1,100000)==1 && Edits.size(799,800)==799);
        System.out.println("OK: identity, preset isolation, grayscale, alpha, scaling, bounds");
    }
}
