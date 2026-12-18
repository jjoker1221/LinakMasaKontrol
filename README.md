<p align="center">
  <img src="app_icon.png" alt="Linak Masa Kontrolü Logo" width="96" />
</p>

<h1 align="center">Linak Masa Kontrolü</h1>

<p align="center">
  Windows 10/11 için <b>LINAK BLE</b> adaptörlü (<code>BLE2LIN</code>, <code>DPG</code>, <code>IKEA IDÅSEN</code>) motorlu masaları doğrudan bilgisayar üzerinden kontrol etmenizi sağlayan açık kaynaklı masaüstü uygulaması.
</p>

<p align="center">
  <img src="main.png" alt="Linak Masa Kontrolü Ana Pencere" width="680" />
</p>

<p align="center">
  <img src="widget.png" alt="Yarı Şeffaf Sabit Mini Widget" />
  <br />
  <sub><em>Ayarlardan açılabilen yarı şeffaf, sürüklenebilir sabit mini widget</em></sub>
</p>

## Özellikler
- **Doğrudan Windows WinRT BLE GATT sürücüsü:** Windows ile eşli masalara reklam (advertising) yapmasa bile hızlıca bağlanır; canlı yükseklik (cm) ve hız verisini okur.
- **Manuel & Hedef Yükseklik Kontrolü:** Basılı tutarak **Yukarı / Aşağı**, **ESC** ile acil durdurma, kaydırıcı veya cm girişiyle doğrudan hedef yüksekliğe gitme.
- **Kayıtlı Konumlar (Presets):** 4 adet özelleştirilebilir hafıza (Oturma, Yüksek Oturma, Ayakta, Özel).
- **Sistem Tepsisi (System Tray):** Pencereyi **X** ile kapattığınızda arka planda çalışmaya devam eder; sağ tık menüsünden kayıtlı konumlara tek tıkla geçebilirsiniz.
- **Yarı Şeffaf Sabit Mini Widget:** Ayarlardan açılabilen, her zaman en üstte duran, sürüklenebilir, anlık cm ve `▲ / ▼` butonlu kompakt pencere.
- **Windows Başlangıcında Otomatik Başlatma:** İsteğe bağlı olarak sistem açılışında doğrudan sistem tepsisinde sessizce başlar.
- **Tek Örnek Koruması:** Zaten arka planda çalışırken tekrar açıldığında mevcut pencereyi öne getirir.

## Kurulum (Son Kullanıcılar İçin)
1. **Releases** sayfasından `LinakMasaKontrol_Setup_1.0.0.exe` dosyasını indirin.
2. Çift tıklayın ve **İleri → Kur → Bitti** adımlarını izleyin *(yönetici izni gerektirmez)*.
3. İlk açılışta uygulama eşli veya yakındaki Linak BLE adaptörünüzü otomatik tarar; cihazınızı seçip **Bağlan**'a basın.

### Windows Güvenlik Duvarı & SmartScreen Hakkında
- **Güvenlik Duvarı:** Uygulama yalnızca yerel **Bluetooth LE** kullanır; internet bağlantısı veya ağ portu açmaz, bu nedenle Windows Güvenlik Duvarı uyarısı çıkarmaz.
- **Windows SmartScreen:** Açık kaynaklı ve ücretli dijital kod imzası (Code Signing Certificate) olmayan yeni bir `.exe` indirildiğinde Windows *"Windows kişisel bilgisayarınızı korudu"* uyarısı gösterebilir. Devam etmek için **Ek bilgi → Yine de çalıştır** seçeneğine tıklayabilirsiniz. İsteyen kullanıcılar aşağıdaki adımlarla kaynak koddan kendileri de derleyebilir.

## İlk Eşleştirme İpuçları
- Masanızı önce **Windows Ayarlar → Bluetooth ve cihazlar** üzerinden eşleştirin (`BLE2LIN ...` / `Desk ...`).
- `BLE2LIN` adaptörleri aynı anda yalnızca **tek** bağlantıya izin verir. Arka planda resmi **Desk Control** uygulaması veya telefon uygulaması bağlıysa önce kapatın.
- `UNREACHABLE` hatası alırsanız cihazı Windows Bluetooth'tan kaldırıp, masanın fişini 10 sn çekip takın ve yeniden eşleştirin.

## Kaynak Koddan Çalıştırma ve Derleme
```powershell
python -m venv .venv
.\.venv\Scripts\pip.exe install -r requirements.txt
.\.venv\Scripts\python.exe app.py
```

### Kurulum Dosyası (Installer) Derleme
```powershell
# 1. PyInstaller (onedir)
.\.venv\Scripts\pyinstaller.exe --noconfirm --onedir --windowed `
  --name LinakMasaKontrol --icon app.ico --version-file version_info.txt `
  --add-data "app.ico;." --add-data "app_icon.png;." `
  --collect-all customtkinter --collect-all bleak --collect-all winrt `
  --collect-all pystray --collect-all PIL app.py

# 2. Inno Setup 6 ile kurulum dosyası üret
ISCC.exe installer.iss
```
Çıktı `installer_output\LinakMasaKontrol_Setup_1.0.0.exe` olarak oluşturulur.

## Lisans
Bu proje [MIT Lisansı](LICENSE) ile lisanslanmıştır.
