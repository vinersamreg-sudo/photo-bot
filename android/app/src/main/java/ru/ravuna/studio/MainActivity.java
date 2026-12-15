package ru.ravuna.studio;

import android.app.*;
import android.content.*;
import android.content.res.ColorStateList;
import android.graphics.*;
import android.graphics.drawable.*;
import android.net.Uri;
import android.os.*;
import android.provider.MediaStore;
import android.view.*;
import android.widget.*;
import java.io.*;
import java.util.concurrent.*;

public final class MainActivity extends Activity {
    private static final int PAPER=0xfff8f5f0, INK=0xff242127, DIM=0xff615b66,
        LILAC=0xffe9e2ee, WHITE=Color.WHITE, PURPLE=0xff62487a;
    private static final ExecutorService IO = Executors.newSingleThreadExecutor();
    private static final String[] ADJUST={"Свет", "Контраст", "Цвет", "Теплота"};
    private static final class Session {
        Bitmap image;
        int[] edit = Edits.preset(0);
        int preset, tool;
        Uri saved;
        volatile boolean busy;
        boolean justSaved;
        volatile String error;
    }
    private Session state;
    private LinearLayout page;
    private ImageView preview;
    private FrameLayout root;
    private ScrollView scroll;
    private int dp(int n) {return Math.round(n*getResources().getDisplayMetrics().density);}
    private LinearLayout row(boolean horizontal) {
        LinearLayout l=new LinearLayout(this);
        l.setOrientation(horizontal?LinearLayout.HORIZONTAL:LinearLayout.VERTICAL);
        l.setGravity(Gravity.CENTER_VERTICAL);
        return l;
    }
    private void add(LinearLayout box, View v, int width, int height, int top) {
        LinearLayout.LayoutParams lp=new LinearLayout.LayoutParams(width>0?dp(width):width,height>0?dp(height):height);
        lp.topMargin=dp(top);
        if(width==0) lp.weight=1;
        box.addView(v,lp);
    }
    private void item(View v,int top) {add(page,v,-1,-2,top);}
    private void gap(LinearLayout l,int n) {add(l,new Space(this),n,1,0);}
    private GradientDrawable panel(int color,int radius) {
        GradientDrawable d=new GradientDrawable(); d.setColor(color); d.setCornerRadius(dp(radius)); return d;
    }
    private TextView label(String msg,int sp,int color,boolean bold) {
        TextView t=new TextView(this);
        t.setText(msg); t.setTextSize(sp); t.setTextColor(color);
        t.setTypeface(Typeface.create(bold?"sans-serif-medium":"sans-serif",0));
        t.setIncludeFontPadding(false); t.setLineSpacing(dp(2),1);
        return t;
    }
    private TextView action(String msg,int bg,int color,Runnable work) {
        TextView t=label(msg,15,color,true);
        t.setGravity(Gravity.CENTER); t.setPadding(dp(13),dp(10),dp(13),dp(10)); t.setMinHeight(dp(48));
        t.setBackground(new RippleDrawable(ColorStateList.valueOf(0x33887599),panel(bg,18),null));
        t.setOnClickListener(v->work.run()); t.setFocusable(true);
        return t;
    }
    private ImageView photo(int res,int radius) {
        ImageView v=new ImageView(this);
        v.setScaleType(ImageView.ScaleType.CENTER_CROP);
        v.setImageResource(res); v.setBackground(panel(LILAC,radius)); v.setClipToOutline(true);
        return v;
    }
    private void note(String msg) {Toast.makeText(this,msg,Toast.LENGTH_LONG).show();}
    private void open(String url) {
        try {startActivity(new Intent(Intent.ACTION_VIEW,Uri.parse(url)));}
        catch (ActivityNotFoundException ex) {note("Установите браузер, чтобы открыть ссылку.");}
    }
    private void startPage() {
        scroll=new ScrollView(this);
        scroll.setVerticalScrollBarEnabled(false);
        page=row(false); page.setGravity(Gravity.TOP);
        int pad=Math.max(dp(20),(getResources().getDisplayMetrics().widthPixels-dp(540))/2);
        page.setPadding(pad,dp(16),pad,dp(28));
        scroll.addView(page);
        root.removeAllViews(); root.addView(scroll);
    }

    @Override public void onCreate(Bundle b) {
        super.onCreate(b);
        root=new FrameLayout(this);
        if (Build.VERSION.SDK_INT>=35) root.setOnApplyWindowInsetsListener((v,insets)->{
            Insets a=insets.getInsets(WindowInsets.Type.systemBars()|WindowInsets.Type.displayCutout());
            v.setPadding(a.left,a.top,a.right,a.bottom); return insets;
        });
        setContentView(root);
        state=(Session)getLastNonConfigurationInstance();
        if(state==null) state=new Session();
        if(state.busy) waitPage(); else render();
    }
    @Override public Object onRetainNonConfigurationInstance() {return state;}
    private void waitPage() {
        root.removeAllViews();
        root.addView(new ProgressBar(this),new FrameLayout.LayoutParams(dp(54),dp(54),Gravity.CENTER));
        tick();
    }
    private void tick() {
        if(isDestroyed() || isFinishing()) return;
        if(state.busy) root.postDelayed(this::tick,120);
        else render();
    }
    private void render() {
        if(state.image==null) home(); else editor();
        if(state.justSaved){state.justSaved=false;showSaved();}
        if(state.error!=null) {note(state.error);state.error=null;}
    }
    private void home() {
        startPage();
        LinearLayout bar=row(true);
        add(bar,photo(R.drawable.ravuna,10),36,36,0);
        gap(bar,10);
        TextView word=label("Ravuna",26,INK,true); word.setLetterSpacing(-.04f);
        add(bar,word,0,-2,0);
        add(bar,action("О сервисе",PAPER,DIM,this::about),-2,-2,0);
        item(bar,0);
        FrameLayout hero=new FrameLayout(this);
        hero.setBackground(panel(LILAC,26)); hero.setClipToOutline(true);
        ImageView portrait=photo(R.drawable.hero,0);
        portrait.setScaleType(ImageView.ScaleType.MATRIX);
        portrait.addOnLayoutChangeListener((v,l,t,r,b,ol,ot,orr,ob)->{
            Drawable drawable=portrait.getDrawable();
            float w=drawable.getIntrinsicWidth(),h=drawable.getIntrinsicHeight();
            float scale=Math.max(v.getWidth()/w,v.getHeight()/h);
            Matrix m=new Matrix();m.setScale(scale,scale);
            m.postTranslate(v.getWidth()-w*scale,(v.getHeight()-h*scale)*.24f);
            portrait.setImageMatrix(m);
        });
        hero.addView(portrait);
        LinearLayout overlay=row(false); overlay.setGravity(Gravity.CENTER_VERTICAL);
        overlay.setPadding(dp(20),dp(22),dp(8),dp(22));
        overlay.setBackground(new GradientDrawable(GradientDrawable.Orientation.LEFT_RIGHT,
            new int[]{0xfff0e2d7,0xdaf0e2d7,0x00f0e2d7,0x00f0e2d7}));
        add(overlay,label("ФОТОСТУДИЯ",11,PURPLE,true),-2,-2,0);
        TextView title=label("Свет, цвет,\nнастроение",28,INK,false);
        title.setTypeface(Typeface.SERIF); title.setLetterSpacing(-.025f);
        add(overlay,title,-2,-2,12);
        add(overlay,action("На примере  ↗",0xeaffffff,INK,()->load(null)),-2,-2,22);
        hero.addView(overlay); add(page,hero,-1,Math.round(235*Math.max(1,getResources().getConfiguration().fontScale)),18);
        TextView choose=action("＋   Выбрать фото",INK,WHITE,this::pick);
        choose.setMinHeight(dp(58)); item(choose,14);
        TextView local=label("Редактирование на устройстве · Без загрузки на сервер",12,DIM,false);
        local.setGravity(Gravity.CENTER);item(local,10);
        item(label("Студия ИИ",22,INK,true),28);
        item(action("Обработать фото с ИИ",INK,WHITE,()->studio("photo",null)),14);
        item(action("Мои работы и баланс",LILAC,INK,()->studio("account",null)),10);
        LinearLayout video=row(true);video.setBackground(panel(LILAC,22));
        video.setPadding(dp(16),dp(16),dp(14),dp(16));
        LinearLayout text=row(false);
        add(text,label("Видео из фотографии",18,INK,true),-1,-2,0);
        add(text,label("Движение и звук по вашему описанию",14,DIM,false),-1,-2,5);
        add(video,text,0,-2,0);gap(video,8);
        add(video,action("199 ₽  ↗",WHITE,INK,()->guide(-1)),-2,-2,0);
        video.setOnClickListener(v->guide(-1));item(video,14);
        for(int i=0;i<SCENES.length;i++){
            int index=i;
            LinearLayout card=row(true); card.setBackground(panel(WHITE,20));
            card.setPadding(dp(10),dp(10),dp(16),dp(10));
            add(card,photo(SCENES[i],12),96,64,0);gap(card,14);
            add(card,label(TITLES[i],16,INK,true),0,-2,0);
            add(card,label("›",24,DIM,false),-2,-2,0);
            card.setOnClickListener(v->guide(index));card.setFocusable(true);item(card,10);
        }
    }
    private void studio(String mode, Uri photo) {
        startActivity(new Intent(this,StudioActivity.class).setData(photo).putExtra("mode",mode));
    }

    private static final int[] SCENES={R.drawable.restore,R.drawable.business,R.drawable.background};
    private static final String[] TITLES={"Реставрация фото","Деловой портрет","Замена фона"};
    private void guide(int index) {
        boolean video=index<0;
        AlertDialog.Builder d=new AlertDialog.Builder(this).setTitle(video?"Видео из фото · 199 ₽":TITLES[index]);
        if(!video){
            ImageView example=photo(SCENES[index],0);
            example.setAdjustViewBounds(true);example.setScaleType(ImageView.ScaleType.FIT_CENTER);
            d.setView(example);
        }
        d.setMessage(video?"Выберите направление, добавьте фото и опишите движение и звук. После оплаты ролик появится в разделе «Мои работы».":
            "На примере показано фото до и после обработки. Добавьте свой снимок и опишите желаемый результат.")
            .setPositiveButton("Продолжить",(a,b)->studio(video?"video":TITLES[index],null)).setNegativeButton("Назад",null).show();
    }
    private void about() {
        String[] links={"Сайт Ravuna","Публичная оферта","Обработка данных","Оплата и возврат","Контакты"};
        String[] paths={"","legal/offer.html","legal/privacy.html","legal/payment-refund.html","contacts.html"};
        new AlertDialog.Builder(this).setTitle("Ravuna · 0.2.0")
            .setItems(links,(dialog,i)->open("https://ravuna.ru/"+paths[i])).show();
    }

    private void pick() {
        Intent picker=new Intent(Intent.ACTION_OPEN_DOCUMENT).setType("image/*").addCategory(Intent.CATEGORY_OPENABLE);
        try {startActivityForResult(picker,11);}
        catch(ActivityNotFoundException ex){note("Не удалось открыть приложение для выбора фотографий.");}
    }
    @Override protected void onActivityResult(int request,int result,Intent data) {
        super.onActivityResult(request,result,data);
        if(request==11 && result==RESULT_OK && data!=null && data.getData()!=null) load(data.getData());
    }
    private void load(Uri uri) {
        Session s=state;
        if(s.busy)return;
        s.busy=true;
        IO.execute(()->{
            try {
                ImageDecoder.Source src=uri==null?ImageDecoder.createSource(getResources(),R.drawable.hero):
                        ImageDecoder.createSource(getContentResolver(),uri);
                s.image=ImageDecoder.decodeBitmap(src,(decoder,info,source)->{
                    int w=info.getSize().getWidth(), h=info.getSize().getHeight(), longest=Math.max(w,h);
                    decoder.setTargetSize(Edits.size(w,longest),Edits.size(h,longest));
                    decoder.setAllocator(ImageDecoder.ALLOCATOR_SOFTWARE);
                    decoder.setTargetColorSpace(ColorSpace.get(ColorSpace.Named.SRGB));
                });
            }catch(IOException|RuntimeException|OutOfMemoryError ex) {
                s.error="Не удалось открыть фото. Попробуйте другой снимок в JPEG или PNG.";
            }finally{s.busy=false;}
        });
        waitPage();
    }

    private LinearLayout chips(String[] options,int selected,java.util.function.IntConsumer listener) {
        HorizontalScrollView strip=new HorizontalScrollView(this);
        strip.setHorizontalScrollBarEnabled(false);
        LinearLayout l=row(true);
        for(int i=0;i<options.length;i++) {
            int k=i;
            TextView t=action(options[i],i==selected?INK:WHITE,i==selected?WHITE:INK,()->listener.accept(k));
            add(l,t,-2,-2,0);
            if(i<options.length-1)gap(l,8);
        }
        strip.addView(l);item(strip,12);
        return l;
    }
    private void mark(LinearLayout l,int selected){
        for(int i=0;i<l.getChildCount();i+=2){
            TextView t=(TextView)l.getChildAt(i);
            boolean on=i/2==selected;
            t.setBackground(panel(on?INK:WHITE,18)); t.setTextColor(on?WHITE:INK);
            t.setSelected(on);
        }
    }
    private void applyPreview() {
        preview.setColorFilter(new ColorMatrixColorFilter(Edits.matrix(state.edit)));
    }
    private void editor() {
        startPage();
        LinearLayout head=row(true);
        add(head,action("‹  Назад",PAPER,INK,this::leave),-2,-2,0);
        TextView name=label("Редактор",18,INK,true); name.setGravity(Gravity.CENTER);
        add(head,name,0,-2,0);
        add(head,action("Сброс",PAPER,PURPLE,()->{
            state.edit=Edits.preset(0);state.preset=0;state.saved=null;editor();
        }),-2,-2,0);
        item(head,0);
        FrameLayout frame=new FrameLayout(this);
        frame.setBackground(panel(0xffeae6e1,22));frame.setClipToOutline(true);
        preview=new ImageView(this);preview.setImageBitmap(state.image);
        preview.setScaleType(ImageView.ScaleType.FIT_CENTER);applyPreview();
        frame.addView(preview);
        TextView compare=action("Оригинал",0xe6ffffff,INK,()->{});
        compare.setTextSize(13);
        compare.setOnClickListener(v->{
            if(preview.getColorFilter()!=null) {
                preview.clearColorFilter();compare.setText("После");
            } else {applyPreview();compare.setText("Оригинал");}
        });
        FrameLayout.LayoutParams cp=new FrameLayout.LayoutParams(-2,-2,Gravity.BOTTOM|Gravity.END);
        cp.setMargins(0,0,dp(10),dp(10));frame.addView(compare,cp);
        int height=getResources().getConfiguration().screenHeightDp;
        add(page,frame,-1,Math.min(495,Math.max(216,height-400)),10);
        TextView value=label("",15,DIM,true);
        SeekBar slider=new SeekBar(this);slider.setMax(200);
        Runnable sync=()->{
            int n=state.edit[state.tool];
            slider.setProgress(n+100);
            value.setText(ADJUST[state.tool]+"   "+(n>0?"+":"")+n);
            slider.setContentDescription(ADJUST[state.tool]);
            applyPreview();compare.setText("Оригинал");
        };
        LinearLayout[] sets=new LinearLayout[2];
        sets[0]=chips(Edits.NAMES,state.preset,n->{
            state.edit=Edits.preset(n);state.preset=n;state.saved=null;
            mark(sets[0],n);sync.run();
        });
        sets[1]=chips(ADJUST,state.tool,n->{
            state.tool=n;mark(sets[1],n);sync.run();
        });
        value.setGravity(Gravity.CENTER);item(value,16);
        slider.setOnSeekBarChangeListener(new SeekBar.OnSeekBarChangeListener(){
            public void onStartTrackingTouch(SeekBar s){}
            public void onStopTrackingTouch(SeekBar s){}
            public void onProgressChanged(SeekBar s,int progress,boolean fromUser){
                if(!fromUser)return;
                state.edit[state.tool]=progress-100;state.saved=null;
                state.preset=-1;mark(sets[0],-1);sync.run();
            }
        });
        sync.run();add(page,slider,-1,48,0);
        TextView save=action("Сохранить в галерею",INK,WHITE,()->{
            if (state.saved!=null) showSaved();else save();
        });
        save.setMinHeight(dp(54));item(save,8);
        TextView size=label("JPEG  ·  "+state.image.getWidth()+" × "+state.image.getHeight()+"  ·  Отдельная копия",13,DIM,false);
        size.setGravity(Gravity.CENTER);item(size,10);
    }

    private void leave(){
        if(state.busy)return;
        if(state.saved!=null || state.preset==0){homeReset();return;}
        new AlertDialog.Builder(this).setTitle("Выйти без сохранения?")
            .setMessage("Правки не сохранятся. Исходный снимок останется без изменений.")
            .setPositiveButton("Выйти",(d,w)->homeReset()).setNegativeButton("Продолжить",null).show();
    }
    private void homeReset(){state=new Session();preview=null;home();}
    @Override public void onBackPressed(){
        if(state.busy)return;
        if(state.image==null)super.onBackPressed();else leave();
    }

    private void save() {
        Session s=state;
        if(s.busy)return;
        s.busy=true;
        ContentResolver resolver=getContentResolver();
        IO.execute(()->{
            Uri pending=null;
            Bitmap output=null;
            try {
                output=Bitmap.createBitmap(s.image.getWidth(),s.image.getHeight(),Bitmap.Config.ARGB_8888);
                Canvas c=new Canvas(output);c.drawColor(WHITE);
                Paint paint=new Paint();
                paint.setColorFilter(new ColorMatrixColorFilter(Edits.matrix(s.edit)));
                c.drawBitmap(s.image,0f,0f,paint);
                ContentValues entry=new ContentValues();
                entry.put(MediaStore.Images.Media.DISPLAY_NAME,"Ravuna_"+System.currentTimeMillis()+".jpg");
                entry.put(MediaStore.Images.Media.RELATIVE_PATH,"Pictures/Ravuna");
                entry.put(MediaStore.Images.Media.MIME_TYPE,"image/jpeg");
                entry.put(MediaStore.Images.Media.IS_PENDING,1);
                pending=resolver.insert(MediaStore.Images.Media.EXTERNAL_CONTENT_URI,entry);
                if(pending==null)throw new IOException();
                try(OutputStream out=resolver.openOutputStream(pending)){
                    if(out==null || !output.compress(Bitmap.CompressFormat.JPEG,95,out))throw new IOException();
                }
                entry.clear();entry.put(MediaStore.Images.Media.IS_PENDING,0);
                if(resolver.update(pending,entry,null,null)!=1)throw new IOException();
                s.saved=pending;pending=null;s.justSaved=true;
            }catch(IOException|RuntimeException|OutOfMemoryError ex) {
                s.error="Не удалось сохранить копию. Проверьте свободное место на устройстве.";
            }finally{
                if(pending!=null)try{resolver.delete(pending,null,null);}catch(RuntimeException ignored){}
                if(output!=null)output.recycle();
                s.busy=false;
            }
        });
        waitPage();
    }

    private void showSaved() {
        new AlertDialog.Builder(this).setTitle("Фото сохранено")
            .setMessage("Копия в альбоме Ravuna. Можно поделиться снимком или продолжить работу в студии ИИ.")
            .setPositiveButton("Поделиться",(dialog,i)->{
                Intent send=new Intent(Intent.ACTION_SEND).setType("image/jpeg")
                    .putExtra(Intent.EXTRA_STREAM,state.saved)
                    .addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION);
                send.setClipData(ClipData.newUri(getContentResolver(),"Ravuna",state.saved));
                try{startActivity(Intent.createChooser(send,"Поделиться фото"));}
                catch(ActivityNotFoundException ex){note("Нет приложений для отправки фото.");}
            }).setNegativeButton("Готово",null)
            .setNeutralButton("Студия ИИ",(d,w)->studio("photo",state.saved)).show();
    }
}
